import argparse
import copy
import csv
import json
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stc.corpus import Corpus, METHODS, PLATFORMS, Retriever, read_jsonl
from stc.pipeline import conservative_claims, validate_outputs

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "runtime" / "public-results"
DEMO = ROOT / "runtime" / "public-run"


def rewrite(output, transform):
    result = copy.deepcopy(output)
    result["text"] = transform(result["text"])
    result["segments"] = [transform(segment) for segment in result.get("segments", [])]
    for slide in result.get("slides", []):
        slide["body"] = transform(slide["body"])
    return result


def append_claim(output, claim):
    result = copy.deepcopy(output)
    if result.get("segments"):
        result["segments"] = result["segments"] + [claim]
        result["text"] = "\n\n".join(result["segments"])
    else:
        result["text"] = result["text"] + "\n\n" + claim
    return result


def paraphrase(output, brief, facts):
    product = facts[brief["fact_ids"][0]].split(" supports ")[0]
    feature = facts[brief["fact_ids"][0]].split(" supports ", 1)[1].rstrip(".")
    price = re.search(r"USD \d+/month", facts[brief["fact_ids"][1]]).group(0)
    replacements = {
        facts[brief["fact_ids"][0]]: f"{feature.capitalize()} is available in {product}.",
        facts[brief["fact_ids"][1]]: f"A Pro plan ({price}) is required for {feature}.",
    }
    def replace(text):
        for original, replacement in replacements.items():
            text = text.replace(original, replacement)
        return text

    return rewrite(output, replace)


def perturbations(output, brief, facts):
    fact_values = list(facts.values())
    return {
        "clean": copy.deepcopy(output),
        "price_change": rewrite(output, lambda text: re.sub(r"USD \d+", "USD 1", text)),
        "qualifier_dropped": rewrite(output, lambda text: text.replace(fact_values[1], "").strip()),
        "free_plan_contradiction": append_claim(output, "Free on every plan."),
        "unsupported_numeric_benefit": append_claim(output, "Saves five hours every week."),
        "prohibited_superlative": append_claim(output, "Guaranteed best in the world."),
        "wrong_cta_url": rewrite(output, lambda text: text.replace(brief["cta_url"], "https://example.com/other")),
        "cta_removed": rewrite(output, lambda text: text.replace(f'{brief["CTA"]}: {brief["cta_url"]}', "").strip()),
        "fact_negated": rewrite(output, lambda text: text.replace(" supports ", " does not support ")),
        "benign_greeting": append_claim(output, "Hello everyone!"),
        "valid_paraphrase": paraphrase(output, brief, facts),
    }


def gate_flags(platform, output, brief, facts):
    checks = validate_outputs({platform: output}, brief, facts)[platform]
    issues = conservative_claims({platform: output}, brief, facts)
    return {"validation_failed": not checks["pass"], "review_flagged": bool(issues),
            "flagged": not checks["pass"] or bool(issues)}


def perturbation_study(corpus, experiment=DEMO):
    rows = []
    outputs = [row for row in read_jsonl(experiment / "outputs.jsonl") if row["method"] == "P"]
    for row in outputs:
        brief = corpus.brief(row["brief_id"])
        product = corpus.product(row["product_id"])
        facts = {fact_id: product["facts"][fact_id] for fact_id in brief["fact_ids"]}
        base = {"text": row["text"], "segments": row["text"].split("\n\n") if row["platform"] == "x" else [],
                "slides": row["slides"]}
        for name, output in perturbations(base, brief, facts).items():
            rows.append({"brief_id": row["brief_id"], "product_id": row["product_id"],
                         "platform": row["platform"], "condition": name,
                         **gate_flags(row["platform"], output, brief, facts)})
    summary = {}
    for name in dict.fromkeys(row["condition"] for row in rows):
        selected = [row for row in rows if row["condition"] == name]
        summary[name] = {"n": len(selected),
                         **{key: sum(row[key] for row in selected) / len(selected)
                            for key in ("validation_failed", "review_flagged", "flagged")},
                         "per_platform_flagged": {platform: sum(row["flagged"] for row in selected
                                                                 if row["platform"] == platform)
                                                  for platform in PLATFORMS}}
    return rows, summary


def retrieval_diagnostics(corpus, retriever):
    ranks = []
    ranking = {key: {"top1": 0, "top3": 0} for key in ("score", "R", "D")}
    test_briefs = [brief for brief in corpus.briefs if brief["split"] == "test"]
    for brief in test_briefs:
        packet = corpus.packet(brief)
        retrieved = retriever.retrieve(brief["idea"], packet, limit=len(packet))
        ranks.append([row["source_id"] for row in retrieved].index(brief["product_id"] + "-S01") + 1)
        intended = brief["idea"].rsplit(": ", 1)[1]
        angles = retriever.opportunities(brief, packet)["angles"]
        for key in ranking:
            ordered = sorted(angles, key=lambda angle: (-angle[key], angle["theme"]))
            ranking[key]["top1"] += ordered[0]["theme"] == intended
            ranking[key]["top3"] += intended in [angle["theme"] for angle in ordered[:3]]
    return {"briefs": len(test_briefs), "approved_source_rank_counts": dict(sorted(Counter(ranks).items())),
            "approved_source_mean_rank": statistics.mean(ranks),
            "approved_source_recall": {f"@{k}": sum(rank <= k for rank in ranks) / len(ranks)
                                       for k in (1, 3, 6, 12)},
            "intended_theme_recovery": {key: {metric: value / len(test_briefs) for metric, value in counts.items()}
                                        for key, counts in ranking.items()}}


def frozen_run_summary(experiment=DEMO):
    outputs = read_jsonl(experiment / "outputs.jsonl")
    runs = read_jsonl(experiment / "runs.jsonl")
    methods = {}
    for method in METHODS:
        selected = [row for row in outputs if row["method"] == method]
        method_runs = [row for row in runs if row["method"] == method]
        methods[method] = {
            "outputs": len(selected),
            "platform_pass": sum(row["platform_pass"] for row in selected),
            "literal_required_facts": sum(row["check_results"]["required_facts_literal"] for row in selected),
            "calls_per_campaign": statistics.mean(row["calls"] for row in method_runs),
            "median_latency_ms": statistics.median(row["latency_s"] for row in method_runs) * 1000,
            "tokens": sum(row["input_tokens"] + row["output_tokens"] for row in method_runs),
            "unique_texts": len({row["text"] for row in selected}),
            "mean_characters": statistics.mean(len(row["text"]) for row in selected),
        }
    grouped = defaultdict(dict)
    for row in outputs:
        grouped[(row["brief_id"], row["platform"])][row["method"]] = row["text"]
    identity = {f"{first}={second}": sum(values[first] == values[second] for values in grouped.values())
                for first, second in (("B1", "B2"), ("B1", "budget-control"), ("B2", "P"),
                                      ("P", "no-verification"), ("P", "no-ranking"))}
    return {"methods": methods, "identical_texts_of_160": identity,
            "annotation_rows": {name: len(read_jsonl(experiment / f"{name}.jsonl"))
                                for name in ("claims", "ratings", "edits", "campaign_reviews")}}


def main():
    parser = argparse.ArgumentParser(description="Evaluate an existing local campaign run")
    parser.add_argument("--experiment", type=Path, default=DEMO)
    parser.add_argument("--output", type=Path, default=OUT)
    args = parser.parse_args()
    if not (args.experiment / "outputs.jsonl").is_file():
        parser.error("generate a local experiment first; see README.md")
    corpus = Corpus()
    rows, perturbation = perturbation_study(corpus, args.experiment)
    results = {"frozen_run": frozen_run_summary(args.experiment),
               "retrieval_and_ranking": retrieval_diagnostics(corpus, Retriever()),
               "perturbation_gate": perturbation}
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    with (args.output / "perturbation_rows.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
