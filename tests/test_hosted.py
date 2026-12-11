import re
import tempfile
import unittest
from pathlib import Path

try:
    from stc.hosted import create_app
except ModuleNotFoundError:  # optional hosted dependency (requirements-hosted.txt)
    create_app = None
from stc.store import Store


@unittest.skipIf(create_app is None, 'Flask not installed; see requirements-hosted.txt')
class HostedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'campaigns.sqlite3')
        self.config = dict(TESTING=True, SECRET_KEY='test-secret', STC_PASSWORD='test-password',
                           STC_ORIGINS=['https://studio.example'])
        self.app = create_app(self.config, store=self.store)
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def login(self):
        page = self.client.get('/login')
        token = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
        return self.client.post('/login', data={'csrf': token, 'password': 'test-password'})

    def test_access_and_origin_protection(self):
        self.assertEqual(self.client.get('/healthz').status_code, 200)
        self.assertEqual(self.client.get('/api/bootstrap').status_code, 401)
        self.assertEqual(self.client.post('/login', data={'password': 'test-password'}).status_code, 403)
        response = self.login()
        self.assertEqual(response.status_code, 302)
        cookie = response.headers['Set-Cookie']
        for flag in ('Secure', 'HttpOnly', 'SameSite=Lax'):
            self.assertIn(flag, cookie)
        self.assertEqual(self.client.get('/api/bootstrap', headers={'Origin':'https://evil.example'}).status_code, 403)
        self.assertEqual(self.client.post('/api/generate', json={'brief_id':'B031'}).status_code, 403)

    def test_generate_export_and_restart_persistence(self):
        self.login()
        boot = self.client.get('/api/bootstrap').json
        headers = {'X-CSRF-Token':boot['token'], 'Origin':'https://studio.example'}
        response = self.client.post('/api/generate', json={'brief_id':'B031'}, headers=headers)
        self.assertEqual(response.status_code, 201)
        campaign = response.json
        self.assertEqual(len(campaign['outputs']), 4)
        cid = campaign['id']
        self.assertTrue(self.client.get('/api/export?id='+cid).data.startswith(b'PK'))
        self.assertEqual(self.client.get('/api/audit?id='+cid).status_code, 200)
        self.assertEqual(self.client.get('/api/metrics?id='+cid).status_code, 200)
        fresh = Store(Path(self.temp.name) / 'campaigns.sqlite3')
        self.assertEqual(fresh.get(cid)['id'], cid)
        response = self.client.post('/api/transition', json={'id':cid, 'version':-1, 'action':'approve'}, headers=headers)
        self.assertEqual(response.status_code, 400)

    def test_secrets_required(self):
        with self.assertRaises(ValueError):
            create_app({'SECRET_KEY':None, 'STC_PASSWORD':None}, store=self.store)
