import copy
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
import csv
import importlib.util
import sys

from stc.corpus import Corpus, METHODS, PLATFORMS, Retriever, build_demo, read_jsonl
from stc.evaluation import agreement, editing_summary, freeze, generate, hierarchical, output_metrics, paired_comparison, ranking_precision
from stc.exports import campaign_zip
from stc.mcp_server import Protocol
from stc.pipeline import Pipeline, TemplateProvider, conservative_claims, validate_outputs
from stc.server import make_server
from stc.store import Store



def load_script(name):
    path=Path(__file__).resolve().parent.parent/'scripts'/f'{name}.py'
    spec=importlib.util.spec_from_file_location(name,path);module=importlib.util.module_from_spec(spec)
    sys.modules[name]=module;spec.loader.exec_module(module);return module

class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temp.name)
        build_demo(self.root / 'data')
        self.corpus = Corpus(self.root / 'data')
        self.pipeline = Pipeline(self.corpus, TemplateProvider())
        self.store = Store(self.root / 'db.sqlite')

    def tearDown(self):
        self.temp.cleanup()

    def campaign(self):
        return self.store.add(self.pipeline.run('B031'))

    def test_corpus_counts_and_splits(self):
        self.assertEqual(len(self.corpus.products), 12)
        self.assertEqual(len(self.corpus.briefs), 60)
        self.assertEqual(sum(b['split']=='test' for b in self.corpus.briefs), 40)
        self.assertEqual(len(self.corpus.gold), 480)
        self.assertTrue(all(e['synthetic'] for e in self.corpus.evidence))

    def test_all_methods_all_briefs(self):
        for method in METHODS:
            for brief in self.corpus.briefs:
                c = self.pipeline.run(brief['brief_id'], method)
                self.assertEqual(set(c['outputs']), set(PLATFORMS))
                self.assertTrue(all(v['pass'] for v in c['checks'].values()), (brief['brief_id'], method, c['checks']))
                self.assertFalse(c['issues'], (method, c['issues']))
                self.assertLessEqual(c['run']['retries'], 2)

    def test_missing_evidence_abstains(self):
        brief = self.corpus.brief('B031')
        packet = [e for e in self.corpus.packet(brief) if e['type'] != 'history']
        self.assertTrue(Retriever().opportunities(brief, packet)['abstained'])

    def test_product_and_date_isolation(self):
        brief = dict(self.corpus.brief('B031'), cutoff_date='2026-08-20')
        packet = self.corpus.packet(brief)
        self.assertTrue(all(e['product_id']=='P07' and e['captured_at']<=brief['cutoff_date'] for e in packet))
        self.assertFalse(any(e['type']=='product' for e in packet))

    def test_deduplication_and_score(self):
        brief = self.corpus.brief('B031')
        packet = self.corpus.packet(brief)
        first = Retriever().opportunities(brief, packet)
        second = Retriever().opportunities(brief, packet+packet)
        for a,b in zip(first['angles'],second['angles']):
            self.assertAlmostEqual(a['D'],b['D'])
            self.assertAlmostEqual(a['score'],.4*a['R']+.3*a['D']+.2*(1-a['C'])+.1*a['F'])

    def test_unknown_claim_and_qualifier(self):
        c = self.campaign()
        c['outputs']['linkedin']['text'] += '\nSaves five hours every week.'
        self.assertTrue(conservative_claims(c['outputs'],c['brief'],c['facts']))
        c['outputs']['x']['text'] = 'Free on every plan.'
        self.assertFalse(validate_outputs(c['outputs'],c['brief'],c['facts'])['x']['pass'])

    def test_approval_requires_review(self):
        c = self.campaign()
        for action in ('approve','schedule'):
            with self.assertRaises(ValueError): self.store.mutate(c['id'],1,action)
        with self.assertRaises(ValueError): self.store.mutate(c['id'],1,'validate')

    def test_edit_invalidates_approval_and_stale_version(self):
        c = self.campaign()
        self.store.mutate(c['id'],1,'validate',{'source_reviewed':True})
        self.store.mutate(c['id'],1,'approve')
        edited=self.store.mutate(c['id'],1,'edit',{'outputs':c['outputs']})
        self.assertIsNone(edited['approval'])
        self.assertEqual(edited['status'],'draft')
        with self.assertRaises(ValueError):self.store.mutate(c['id'],1,'approve')

    def test_schedule_binding_and_idempotence(self):
        c = self.campaign()
        future = datetime.now(timezone.utc)+timedelta(hours=1)
        c = self.store.mutate(c['id'],1,'edit',{'schedule':future.isoformat()})
        self.store.mutate(c['id'],2,'validate',{'source_reviewed':True})
        self.store.mutate(c['id'],2,'approve')
        self.store.mutate(c['id'],2,'schedule')
        self.assertFalse(self.store.dispatch_due())
        receipts = self.store.dispatch_due(future+timedelta(seconds=1))
        self.assertEqual(len(receipts),1)
        self.assertFalse(receipts[0]['external_publication'])
        self.assertFalse(self.store.dispatch_due(future+timedelta(seconds=2)))
        with self.assertRaises(ValueError): self.store.mutate(c['id'],2,'edit',{})

    def test_cancel_invalidates_approval(self):
        c=self.campaign()
        c=self.store.mutate(c['id'],1,'edit',{'schedule':(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()})
        for action in ('validate','approve','schedule'):
            c=self.store.mutate(c['id'],c['version'],action,{'source_reviewed':True})
        c=self.store.mutate(c['id'],c['version'],'cancel')
        self.assertEqual(c['status'],'draft')
        self.assertIsNone(c['approval'])

    def test_unsafe_url(self):
        with self.assertRaises(ValueError): self.pipeline.run('B031',overrides={'cta_url':'javascript:alert(1)'})

    def test_export_contains_four_platforms_and_graphics(self):
        c = self.campaign()
        with zipfile.ZipFile(io.BytesIO(campaign_zip(c))) as z:
            for p in PLATFORMS:self.assertIn(p+'.txt',z.namelist())
            self.assertIn('assets/instagram-01.svg',z.namelist())

    def test_illustrative_metrics(self):
        claims=[{'claim_text':str(i),'final_label':label,'matched_fact_id':'F1' if i==0 else None} for i,label in enumerate(('supported','contradicted','unsupported'))]
        metrics=output_metrics({'text':'draft','platform_pass':True},claims,[{'fact_id':'F1'},{'fact_id':'F2'}])
        self.assertAlmostEqual(metrics['fp'],1/3)
        self.assertAlmostEqual(metrics['error'],2/3)
        self.assertEqual(metrics['rfc'],.5)

    def test_zero_claim_and_failed_output(self):
        m=output_metrics({'text':'','status':'failed','platform_pass':True},[],[{'fact_id':'F'}])
        self.assertIsNone(m['fp']);self.assertIsNone(m['error'])
        self.assertEqual(m['rfc'],0);self.assertEqual(m['platform_pass'],0)

    def test_product_weighting(self):
        rows=[{'product_id':'A','brief_id':'1','fp':1}]*8+[{'product_id':'B','brief_id':'2','fp':0}]
        self.assertEqual(hierarchical(rows,'fp')['mean'],.5)

    def test_paired_common_set_and_bootstrap(self):
        rows=[{'product_id':'A','brief_id':'1','platform':'x','method':'P','error':.1},
              {'product_id':'A','brief_id':'1','platform':'x','method':'B2','error':.2},
              {'product_id':'B','brief_id':'2','platform':'x','method':'P','error':None},
              {'product_id':'B','brief_id':'2','platform':'x','method':'B2','error':.8}]
        result=paired_comparison(rows)
        self.assertEqual(result['paired_outputs'],1)
        self.assertEqual(result['excluded_pairs'],1)
        self.assertAlmostEqual(result['difference'],-.1)
        self.assertAlmostEqual(result['relative_error_reduction_pct'],50)
        self.assertEqual(result['paired_products'],1)
        self.assertEqual(result['omitted_resamples'],0)

    def test_undefined_kappa(self):
        self.assertIsNone(agreement([{'rater_1':'supported','rater_2':'supported'}])['kappa'])

    def test_ranking_diagnostic(self):
        self.assertIsNone(ranking_precision([],{}))
        self.assertEqual(ranking_precision([{'theme':str(i),'score':i} for i in range(4)],{'3':True,'2':True}),2/3)

    def test_editing_caps_failures(self):
        result=editing_summary([{'method':'B1','active_edit_s':1300,'approved':False,'timeout':True},{'method':'P','active_edit_s':900,'approved':True,'timeout':False}])
        self.assertEqual(result['B1']['median_capped_s'],1200)
        self.assertIsNone(result['B1']['median_completed_s'])
        self.assertEqual(result['reduction_pct'],25)

    def test_frozen_fallback_scope(self):
        manifest=freeze(self.corpus,self.root/'experiment','fallback')
        self.assertEqual(len(manifest['primary_briefs']),40)
        self.assertEqual(len(manifest['secondary_briefs']),16)
        with self.assertRaises(ValueError):freeze(self.corpus,self.root/'experiment')

    def test_blinded_packets_do_not_reveal_method(self):
        freeze(self.corpus,self.root/'blinded','fallback')
        generate(self.corpus,self.root/'blinded')
        packets=read_jsonl(self.root/'blinded'/'blinded_packets.jsonl')
        outputs=read_jsonl(self.root/'blinded'/'outputs.jsonl')
        key=read_jsonl(self.root/'blinded'/'blinded_key.jsonl')
        self.assertTrue(all('method' not in p and 'output_id' not in p for p in packets))
        self.assertFalse({p['packet_id'] for p in packets} & {o['output_id'] for o in outputs})
        self.assertEqual({k['packet_id'] for k in key},{p['packet_id'] for p in packets})
        self.assertEqual({k['output_id'] for k in key},{o['output_id'] for o in outputs})

    def test_critique_issues_survive_review(self):
        c=self.campaign(); c['critique_issues']=['unsupported xyz']; c['issues']=['unsupported xyz']
        self.store.add({**c,'id':'critique-case'})
        reviewed=self.store.mutate('critique-case',1,'validate',{'source_reviewed':True})
        self.assertIn('unsupported xyz',reviewed['issues'])
        self.assertIn('unsupported xyz',reviewed['review']['issues_reviewed'])

    def test_failed_campaign_can_be_repaired_by_edit(self):
        c=self.campaign(); broken={**c,'id':'broken-case','outputs':{},'assets':[]}
        self.store.add(broken)
        repaired=self.store.mutate('broken-case',1,'edit',{'outputs':c['outputs']})
        self.assertEqual(set(repaired['outputs']),set(PLATFORMS))

    def test_dispatch_isolates_poisoned_campaign(self):
        good=self.campaign()
        future=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()
        self.store.mutate(good['id'],1,'edit',{'schedule':future})
        good=self.store.get(good['id'])
        self.store.mutate(good['id'],good['version'],'validate',{'source_reviewed':True})
        self.store.mutate(good['id'],good['version'],'approve')
        self.store.mutate(good['id'],good['version'],'schedule')
        poison={**good,'id':'poison-case','schedule':'not-a-date'}
        self.store.add(poison)
        receipts=self.store.dispatch_due(datetime.now(timezone.utc)+timedelta(days=2))
        self.assertEqual(len(receipts),1)
        self.assertEqual(self.store.get(good['id'])['status'],'published')

    def test_checker_covers_segments_unknown_keys_and_negation(self):
        c=self.campaign()
        outputs=copy.deepcopy(c['outputs']); outputs['linkedin']['segments']=['Saves five hours.']
        self.assertFalse(validate_outputs(outputs,c['brief'],c['facts'])['linkedin']['pass'])
        outputs=copy.deepcopy(c['outputs']); outputs['x']['alt']='Saves five hours.'
        self.assertFalse(validate_outputs(outputs,c['brief'],c['facts'])['x']['pass'])
        outputs=copy.deepcopy(c['outputs'])
        outputs['linkedin']['text']=outputs['linkedin']['text'].replace('CalendarFlow supports','It is false that CalendarFlow supports')
        self.assertFalse(validate_outputs(outputs,c['brief'],c['facts'])['linkedin']['required_facts_literal'])
        outputs=copy.deepcopy(c['outputs']); outputs['facebook']['text']+=' guaran\u200bteed www.evil.example'
        self.assertFalse(validate_outputs(outputs,c['brief'],c['facts'])['facebook']['pass'])

    def test_paraphrase_and_greeting_are_not_flagged(self):
        c=self.campaign(); outputs=copy.deepcopy(c['outputs'])
        outputs['linkedin']['text']=outputs['linkedin']['text'].replace(
            'CalendarFlow supports one-way Google Calendar sync.',
            'One-way Google Calendar sync is available in CalendarFlow.').replace(
            'One-way google calendar sync requires Pro at USD 12/month.',
            'A Pro plan (USD 12/month) is required for one-way Google Calendar sync.')
        outputs['linkedin']['text']+='\nHello everyone!'
        self.assertTrue(validate_outputs(outputs,c['brief'],c['facts'])['linkedin']['pass'])
        self.assertFalse([i for i in conservative_claims(outputs,c['brief'],c['facts']) if i.startswith('linkedin')])

    def test_mcp_handshake_order(self):
        p=Protocol(self.corpus,self.store)
        p.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
        response=p.handle({'jsonrpc':'2.0','id':1,'method':'tools/list'})
        self.assertIn('error',response)

    @unittest.skip("Private annotation kit is not part of the public snapshot")
    def test_annotation_kit_blinding_and_analysis(self):
        kit=load_script('make_annotation_kit');analyze=load_script('analyze_annotation_pilot')
        result=kit.make_kit(self.root/'kit',self.corpus)
        self.assertEqual(result['outputs'],96)
        packets=read_jsonl(self.root/'kit'/'rater'/'packets.jsonl')
        self.assertTrue(all('method' not in p and 'output_id' not in p for p in packets))
        with self.assertRaises(ValueError):analyze.analyze(self.root/'kit',self.corpus)
        for name in ('claims_rater1','claims_rater2'):
            rows=list(csv.DictReader(open(self.root/'kit'/'rater'/f'{name}.csv')))
            for row in rows:row['label']='supported'
            with open(self.root/'kit'/'returned'/f'{name}.csv','w',newline='') as stream:
                writer=csv.DictWriter(stream,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
        rows=list(csv.DictReader(open(self.root/'kit'/'returned'/'claims_final.csv')))
        for row in rows:row['final_label']='supported'
        with open(self.root/'kit'/'returned'/'claims_final.csv','w',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
        for name in ('ratings_rater1','ratings_rater2'):
            rows=list(csv.DictReader(open(self.root/'kit'/'rater'/f'{name}.csv')))
            for row in rows:
                for dimension in analyze.DIMENSIONS:row[dimension]='4'
            with open(self.root/'kit'/'returned'/f'{name}.csv','w',newline='') as stream:
                writer=csv.DictWriter(stream,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
        summary=analyze.analyze(self.root/'kit',self.corpus)
        self.assertEqual(summary['agreement']['raw_agreement'],1)
        self.assertEqual(summary['methods']['P']['fp']['mean'],1)

    def test_provider_failure_recorded(self):
        class Broken(TemplateProvider):
            def generate(self,context):raise RuntimeError('unavailable')
        c=Pipeline(self.corpus,Broken()).run('B031')
        self.assertIsNotNone(c['run']['failure'])
        self.assertTrue(all(not v['pass'] for v in c['checks'].values()))

    def test_mcp_handshake_and_authorization(self):
        p=Protocol(self.corpus,self.store)
        response=p.handle({'jsonrpc':'2.0','id':1,'method':'initialize'})
        self.assertEqual(response['result']['protocolVersion'],'2025-11-25')
        p.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
        self.assertEqual(len(p.handle({'jsonrpc':'2.0','id':2,'method':'tools/list'})['result']['tools']),5)
        c=self.campaign()
        with self.assertRaises(ValueError):p.call('schedule_approved',{'campaign_id':c['id'],'version':1})
        with self.assertRaises(ValueError):p.call('generate_campaign',{'brief_id':'B031','approve':True})

    def test_http_end_to_end_and_csrf(self):
        server=make_server(0,self.corpus,self.store)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        base=f'http://127.0.0.1:{server.server_port}'
        try:
            try:
                with urllib.request.urlopen(base+'/api/bootstrap') as r:bootstrap=json.load(r)
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, PermissionError):
                    self.skipTest('Environment denies local sockets; in-process HTTP coverage runs separately')
                raise
            req=urllib.request.Request(base+'/api/generate',data=b'{"brief_id":"B031"}',headers={'Content-Type':'application/json'})
            with self.assertRaises(urllib.error.HTTPError) as error:urllib.request.urlopen(req)
            self.assertEqual(error.exception.code,403)
            req.add_header('X-CSRF-Token',bootstrap['token'])
            with urllib.request.urlopen(req) as r:c=json.load(r)
            self.assertEqual(len(c['outputs']),4)
            for asset, mime in [('/', 'text/html'), ('/style.css', 'text/css'), ('/app.js', 'text/javascript')]:
                with urllib.request.urlopen(base+asset) as response:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(response.headers['Content-Type'].startswith(mime))
                    self.assertTrue(response.read(32))
            evil=urllib.request.Request(base+'/api/bootstrap',headers={'Origin':'https://attacker.example'})
            with self.assertRaises(urllib.error.HTTPError):urllib.request.urlopen(evil)
        finally:
            server.shutdown();server.server_close();thread.join()

    def test_http_in_process_and_csrf(self):
        server=make_server(0,self.corpus,self.store)
        class MemoryConnection:
            def __init__(self,raw):self.raw=io.BytesIO(raw);self.sent=bytearray()
            def makefile(self,*args):return self.raw
            def sendall(self,content):self.sent.extend(content)
        def request(path,body=None,token=None,origin=None):
            payload=json.dumps(body).encode() if body is not None else b''
            headers=[f'{"POST" if body is not None else "GET"} {path} HTTP/1.0',f'Host: 127.0.0.1:{server.server_port}']
            if body is not None:headers += ['Content-Type: application/json',f'Content-Length: {len(payload)}']
            if token:headers.append('X-CSRF-Token: '+token)
            if origin:headers.append('Origin: '+origin)
            connection=MemoryConnection(('\r\n'.join(headers)+'\r\n\r\n').encode()+payload)
            server.RequestHandlerClass(connection,('127.0.0.1',1),server)
            head,content=bytes(connection.sent).split(b'\r\n\r\n',1)
            return int(head.split()[1]),json.loads(content)
        try:
            code,boot=request('/api/bootstrap');self.assertEqual(code,200)
            self.assertEqual(request('/api/generate',{'brief_id':'B031'})[0],403)
            code,c=request('/api/generate',{'brief_id':'B031'},boot['token'])
            self.assertEqual(code,201);self.assertEqual(len(c['outputs']),4)
            self.assertEqual(request('/api/bootstrap',origin='https://attacker.example')[0],403)
        finally:server.server_close()


if __name__=='__main__':unittest.main()
