import argparse
import csv
import hashlib
import json
import random
import secrets
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from .corpus import Corpus, METHODS, PLATFORMS, ROOT, read_jsonl, write_jsonl
from .pipeline import Pipeline, PROMPT_VERSION, CHECK_VERSION, digest, provider_from_env

LABELS = ("supported", "contradicted", "unsupported")


def mean(values):
    values = [v for v in values if v is not None]
    return statistics.mean(values) if values else None


def percentile(values, p):
    values = sorted(values)
    if not values:
        return None
    at = (len(values) - 1) * p
    lower = int(at)
    return values[lower] + (values[min(lower + 1, len(values)-1)] - values[lower]) * (at-lower)


def agreement(claims):
    pairs = [(c["rater_1"], c["rater_2"]) for c in claims if c.get("rater_1") in LABELS and c.get("rater_2") in LABELS]
    if not pairs:
        return {"n": 0, "raw_agreement": None, "kappa": None}
    observed = sum(a == b for a, b in pairs) / len(pairs)
    a, b = Counter(x[0] for x in pairs), Counter(x[1] for x in pairs)
    expected = sum(a[label]*b[label] for label in LABELS) / len(pairs)**2
    return {"n": len(pairs), "raw_agreement": observed, "kappa": (observed-expected)/(1-expected) if expected < 1 else None}


def output_metrics(output, claims, gold):
    seen, retained = set(), []
    for claim in claims:
        normalized = " ".join(claim["claim_text"].lower().split())
        if normalized in seen:
            raise ValueError("Duplicate atomic claims must be reconciled before analysis")
        seen.add(normalized)
        if claim.get("final_label") not in LABELS:
            raise ValueError("Every retained claim requires an adjudicated final label")
        retained.append(claim)
    counts = Counter(c["final_label"] for c in retained)
    total = sum(counts.values())
    required = {g["fact_id"] for g in gold}
    if not required:
        raise ValueError("Every attempted case needs prespecified required facts")
    matched = {c.get("matched_fact_id") for c in retained if c["final_label"] == "supported"}
    complete = bool(output.get("text")) and output.get("status") != "failed"
    return {"fp": counts["supported"]/total if total else None,
            "error": (counts["contradicted"]+counts["unsupported"])/total if total else None,
            "contradicted": counts["contradicted"]/total if total else None,
            "unsupported": counts["unsupported"]/total if total else None,
            "rfc": len(required & matched)/len(required) if output.get("text") else 0,
            "platform_pass": int(bool(output.get("platform_pass")) and complete),
            "completion": int(complete), "zero_claim": int(total == 0), "claim_count": total}


def hierarchical(rows, metric):
    grouped = defaultdict(lambda: defaultdict(list))
    for row in rows:
        grouped[row["product_id"]][row["brief_id"]].append(row[metric])
    products, briefs, output_count = {}, 0, 0
    for pid, product in grouped.items():
        brief_means = [mean(values) for values in product.values()]
        briefs += sum(value is not None for value in brief_means)
        output_count += sum(v is not None for values in product.values() for v in values)
        products[pid] = mean(brief_means)
    return {"mean": mean(products.values()), "per_product": products,
            "evaluable_outputs": output_count, "evaluable_briefs": briefs,
            "evaluable_products": sum(v is not None for v in products.values())}


def paired_comparison(rows, first="P", second="B2", metric="error", seed=17, resamples=2000):
    index = {(r["method"], r["brief_id"], r["platform"]): r for r in rows}
    keys = {(r["brief_id"], r["platform"]) for r in rows if r["method"] in (first, second)}
    paired, excluded = [], 0
    for bid, platform in sorted(keys):
        a, b = index.get((first, bid, platform)), index.get((second, bid, platform))
        if a is None or b is None or a[metric] is None or b[metric] is None:
            excluded += 1
            continue
        paired.append({"product_id": a["product_id"], "brief_id": bid, "difference": a[metric]-b[metric], "a": a[metric], "b": b[metric]})
    summary = hierarchical(paired, "difference")
    product_diffs = summary["per_product"]
    all_products = sorted(pid for pid, value in product_diffs.items() if value is not None)
    rng, samples, omitted = random.Random(seed), [], 0
    for _ in range(resamples):
        value = mean(product_diffs.get(pid) for pid in rng.choices(all_products, k=len(all_products))) if all_products else None
        if value is None:
            omitted += 1
        else:
            samples.append(value)
    a, b = hierarchical(paired, "a")["mean"], hierarchical(paired, "b")["mean"]
    return {"first": first, "second": second, "metric": metric, "difference": summary["mean"],
            "ci95": [percentile(samples, .025), percentile(samples, .975)], "paired_outputs": len(paired),
            "excluded_pairs": excluded, "omitted_resamples": omitted, "resamples": resamples,
            "paired_products": len(all_products),
            "per_product": product_diffs, "relative_error_reduction_pct": 100*(b-a)/b if metric == "error" and b is not None and b > 0 else None}


def ranking_precision(angles, labels, key="score"):
    if len(angles) < 3:
        return None
    top = sorted(angles, key=lambda a: (-a[key], a["theme"]))[:3]
    return sum(bool(labels.get(a["theme"], False)) for a in top)/3


def editing_summary(edits):
    for row in edits:
        if (row.get("method") not in ("B1", "B2", "P") or isinstance(row.get("active_edit_s"), bool)
                or not isinstance(row.get("active_edit_s"), (int, float)) or row["active_edit_s"] < 0
                or not isinstance(row.get("approved"), bool) or not isinstance(row.get("timeout"), bool)):
            raise ValueError("Editing rows require a primary method, non-negative time, and boolean outcomes")
    summaries = {}
    for method in ("B1", "B2", "P"):
        rows = [r for r in edits if r["method"] == method]
        capped = [min(1200, r["active_edit_s"]) for r in rows]
        completed = [r["active_edit_s"] for r in rows if r["approved"] and not r["timeout"]]
        summaries[method] = {"sessions": len(rows), "approval_rate": mean(int(r["approved"]) for r in rows),
                             "median_capped_s": statistics.median(capped) if capped else None,
                             "median_completed_s": statistics.median(completed) if completed else None,
                             "completed_sessions": len(completed)}
    baseline, full = summaries["B1"]["median_capped_s"], summaries["P"]["median_capped_s"]
    summaries["reduction_pct"] = 100*(baseline-full)/baseline if baseline and full is not None else None
    return summaries


def freeze(corpus, destination, scope="full", seed=17):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / "manifest.json"
    if path.exists():
        raise ValueError("A frozen manifest already exists; use a new experiment directory")
    rng = random.Random(seed)
    test = [b for b in corpus.briefs if b["split"] == "test"]
    secondary = []
    for pid in sorted({b["product_id"] for b in test}):
        ids = sorted(b["brief_id"] for b in test if b["product_id"] == pid)
        secondary += ids if scope == "full" else sorted(rng.sample(ids, 2))
    provider = provider_from_env()
    pipeline = Pipeline(corpus, provider)
    manifest = {"scope": scope, "seed": seed, "primary_briefs": [b["brief_id"] for b in test],
                "secondary_briefs": secondary, "corpus_sha256": corpus.digest(), "model": provider.name,
                "retrieval": pipeline.retriever.model_name or "lexical-cosine", "prompt_version": PROMPT_VERSION,
                "check_version": CHECK_VERSION, "temperature": 0, "max_output_tokens": 2500,
                "weights": [.4, .3, .2, .1], "synthetic": all(p["synthetic"] for p in corpus.products),
                "budget_control": "Three generation and three review calls. Same maximum six-call, 15000-output-token ceiling as P; generic review instead of evidence critique. Actual calls, input and output tokens reported separately."}
    manifest["manifest_sha256"] = digest(manifest)
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def generate(corpus, destination):
    destination = Path(destination)
    manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
    expected = manifest.pop("manifest_sha256")
    if digest(manifest) != expected or corpus.digest() != manifest["corpus_sha256"]:
        raise ValueError("Frozen configuration or corpus changed")
    pipeline = Pipeline(corpus)
    if pipeline.provider.name != manifest["model"] or (pipeline.retriever.model_name or "lexical-cosine") != manifest["retrieval"]:
        raise ValueError("Provider or retrieval differs from frozen configuration")
    if manifest.get("prompt_version") != PROMPT_VERSION or manifest.get("check_version") != CHECK_VERSION:
        raise ValueError("Prompt or check version differs from frozen configuration")
    artifacts = ("outputs.jsonl", "runs.jsonl", "blinded_packets.jsonl", "blinded_key.jsonl",
                 "claims.jsonl", "ratings.jsonl", "edits.jsonl", "campaign_reviews.jsonl",
                 "annotation_completion.csv", "editing_assignments.jsonl", "results.json")
    if any((destination / name).exists() for name in artifacts):
        raise ValueError("Experiment artifacts already exist; preserve the original experiment")
    rows, runs, packages, blinded_key = [], [], [], []
    for method in METHODS:
        briefs = manifest["primary_briefs"] if method in ("B1", "B2", "P") else manifest["secondary_briefs"]
        for bid in briefs:
            campaign = pipeline.run(bid, method)
            runs.append(dict(campaign["run"], brief_id=bid, method=method))
            for platform in PLATFORMS:
                output = campaign["outputs"].get(platform, {})
                oid = hashlib.sha256(f'{expected}:{bid}:{method}:{platform}'.encode()).hexdigest()[:20]
                row = {"output_id": oid, "brief_id": bid, "product_id": campaign["brief"]["product_id"],
                       "platform": platform, "method": method, "run_id": campaign["run"]["run_id"],
                       "text": output.get("text", ""), "slides": output.get("slides", []),
                       "asset_ids": [a["asset_id"] for a in campaign["assets"]] if platform == "instagram" else [],
                       "retrieved_ids": [e["source_id"] for e in campaign["evidence"]] if method not in ("B1", "budget-control") else [],
                       "status": "failed" if campaign["run"]["failure"] else "draft",
                       "platform_pass": campaign["checks"][platform]["pass"], "check_results": campaign["checks"][platform]}
                rows.append(row)
                packet_id = secrets.token_hex(16)
                blinded_key.append({"packet_id": packet_id, "output_id": oid, "method": method})
                packet = {"packet_id": packet_id, **{k: row[k] for k in ("brief_id", "product_id", "platform", "text", "slides")}}
                packet["source_packet"] = corpus.packet(campaign["brief"])
                packet["required_facts"] = [g for g in corpus.gold if g["brief_id"] == bid and g["platform"] == platform]
                packages.append(packet)
    random.Random(manifest["seed"]).shuffle(packages)
    write_jsonl(destination / "outputs.jsonl", rows)
    write_jsonl(destination / "runs.jsonl", runs)
    write_jsonl(destination / "blinded_packets.jsonl", packages)
    write_jsonl(destination / "blinded_key.jsonl", blinded_key)
    for table in ("claims", "ratings", "edits", "campaign_reviews"):
        write_jsonl(destination / f"{table}.jsonl", [])
    with (destination / "annotation_completion.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["packet_id", "segmentation_reviewed", "rater_1_done", "rater_2_done", "adjudicated"])
        writer.writerows([p["packet_id"], "", "", "", ""] for p in packages)
    assignments = []
    ids = manifest["primary_briefs"]
    for participant in range(6):
        sample = random.Random(manifest["seed"] + participant).sample(ids, 6)
        order = ["B1", "B2", "P"] * 2
        order = order[participant % 3:] + order[:participant % 3]
        for index, (bid, method) in enumerate(zip(sample, order), 1):
            assignments.append({"participant_id": f"participant-{participant+1}", "task_order": index, "brief_id": bid, "method": method})
    write_jsonl(destination / "editing_assignments.jsonl", assignments)
    return {"output_rows": len(rows), "runs": len(runs), "mode": pipeline.provider.name,
            "notice": "Generated outputs only. No human annotations or quality results have been measured."}


def analyze(corpus, destination):
    destination = Path(destination)
    outputs, claims = read_jsonl(destination / "outputs.jsonl"), read_jsonl(destination / "claims.jsonl")
    key_path = destination / "blinded_key.jsonl"
    packet_to_output = {r["packet_id"]: r["output_id"] for r in read_jsonl(key_path)} if key_path.exists() else {}
    for claim in claims:
        claim["output_id"] = packet_to_output.get(claim.get("packet_id"), claim.get("output_id"))
    with (destination / "annotation_completion.csv").open(encoding="utf-8", newline="") as stream:
        complete = {packet_to_output.get(r.get("packet_id"), r.get("output_id")): all(r[k].lower() in ("true", "1", "yes") for k in ("segmentation_reviewed", "rater_1_done", "rater_2_done", "adjudicated")) for r in csv.DictReader(stream)}
    if any(not complete.get(o["output_id"]) for o in outputs):
        raise ValueError("Complete independent annotations and adjudication for every output before analysis")
    ids = {o["output_id"] for o in outputs}
    if len(ids) != len(outputs):
        raise ValueError("Duplicate output IDs")
    claim_ids = [c.get("claim_id") for c in claims]
    if len(set(claim_ids)) != len(claim_ids):
        raise ValueError("Duplicate claim IDs")
    if any(c["output_id"] not in ids or c.get("rater_1") not in LABELS or c.get("rater_2") not in LABELS for c in claims):
        raise ValueError("Claims must reference an output and contain both independent labels")
    rows = []
    for output in outputs:
        gold = [g for g in corpus.gold if g["brief_id"] == output["brief_id"] and g["platform"] == output["platform"]]
        annotated = [c for c in claims if c["output_id"] == output["output_id"]]
        rows.append(dict(output, **output_metrics(output, annotated, gold)))
    ratings = read_jsonl(destination / "ratings.jsonl")
    rating_keys = [(r.get("packet_id", r.get("output_id")), r.get("rater_id")) for r in ratings]
    if len(set(rating_keys)) != len(rating_keys):
        raise ValueError("Duplicate ratings for an output and rater")
    for rating in ratings:
        rating["output_id"] = packet_to_output.get(rating.get("packet_id"), rating.get("output_id"))
    dimensions = ("relevance", "brand", "channel_fit", "useful_detail")
    for rating in ratings:
        if rating.get("output_id") not in ids or any(isinstance(rating.get(d), bool)
                or not isinstance(rating.get(d), (int, float)) or not 1 <= rating[d] <= 5 for d in dimensions):
            raise ValueError("Ratings require an output and four scores in [1,5]")
    for row in rows:
        for dimension in dimensions:
            row[dimension] = mean(r[dimension] for r in ratings if r["output_id"] == row["output_id"])
    runs = read_jsonl(destination / "runs.jsonl")
    edits = read_jsonl(destination / "edits.jsonl")
    summary = {"agreement": agreement(claims), "methods": {}, "comparisons": [], "editing": editing_summary(edits)}
    for method in METHODS:
        selected = [r for r in rows if r["method"] == method]
        run_rows = [r for r in runs if r["method"] == method]
        summary["methods"][method] = {metric: hierarchical(selected, metric) for metric in
                                             ("fp", "error", "contradicted", "unsupported", "rfc", "platform_pass", "completion", "zero_claim") + dimensions}
        complete_campaigns = sum(all(r["completion"] for r in selected if r["brief_id"] == bid) and
                                 len([r for r in selected if r["brief_id"] == bid]) == 4 for bid in {r["brief_id"] for r in selected})
        reviews = [r for r in read_jsonl(destination / "campaign_reviews.jsonl") if r["method"] == method and r.get("complete")]
        approved_ids = {r["run_id"] for r in edits if r["method"] == method and r.get("approved")}
        total_cost = sum(r["cost_usd"] for r in run_rows) if all(r["cost_usd"] is not None for r in run_rows) else None
        summary["methods"][method]["operations"] = {"attempted_outputs": len(selected), "complete_campaigns": complete_campaigns,
             "failures": sum(r["status"] == "failed" for r in selected), "pooled_claim_count": sum(r["claim_count"] for r in selected),
             "latency_median_s": percentile([r["latency_s"] for r in run_rows], .5),
             "latency_p90_s": percentile([r["latency_s"] for r in run_rows], .9),
             "cost_per_attempt_usd": mean(r["cost_usd"] for r in run_rows) if all(r["cost_usd"] is not None for r in run_rows) else None,
             "approved_campaigns": len(approved_ids), "total_cost_usd": total_cost,
             "cost_per_approved_campaign_usd": total_cost/len(approved_ids) if approved_ids and total_cost is not None else None,
             "cross_channel_contradiction_rate": mean(int(r["contradiction"]) for r in reviews), "reviewed_complete_campaigns": len(reviews)}
        summary["methods"][method]["per_platform"] = {p: {m: hierarchical([r for r in selected if r["platform"] == p], m) for m in ("fp", "rfc", "platform_pass")} for p in PLATFORMS}
    for second in ("B1", "B2"):
        summary["comparisons"].append(paired_comparison(rows, second=second))
    for second in ("no-ranking", "no-verification", "budget-control"):
        eligible = {r["brief_id"] for r in rows if r["method"] == second}
        summary["comparisons"].append(paired_comparison([r for r in rows if r["brief_id"] in eligible], second=second))
    (destination / "results.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["freeze", "generate", "analyze"])
    parser.add_argument("--directory", default="experiments/demo")
    parser.add_argument("--data", default=str(ROOT / "data"))
    parser.add_argument("--scope", choices=["full", "fallback"], default="full")
    args = parser.parse_args()
    corpus = Corpus(args.data)
    if args.action == "freeze":
        result = freeze(corpus, args.directory, args.scope)
    elif args.action == "generate":
        result = generate(corpus, args.directory)
    else:
        result = analyze(corpus, args.directory)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
