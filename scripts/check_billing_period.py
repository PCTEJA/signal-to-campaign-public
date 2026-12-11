"""Reproduce the report's separate billing-period probe without editing the project."""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment", type=Path, default=Path("runtime/public-run"))
    options = parser.parse_args()
    project = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(project))
    from scripts.final_evaluation import Corpus, gate_flags, read_jsonl, rewrite

    corpus = Corpus(project / "data")
    tested, clean_flagged, altered_flagged, validation_failed, review_flagged = (
        Counter() for _ in range(5)
    )
    for row in read_jsonl(options.experiment / "outputs.jsonl"):
        if row["method"] != "P":
            continue
        platform = row["platform"]
        brief = corpus.brief(row["brief_id"])
        product = corpus.product(row["product_id"])
        facts = {key: product["facts"][key] for key in brief["fact_ids"]}
        base = {
            "text": row["text"],
            "segments": row["text"].split("\n\n") if platform == "x" else [],
            "slides": row["slides"],
        }
        if "/month" not in base["text"]:
            raise ValueError(f"Monthly cadence absent from {row['brief_id']} / {platform}")
        changed = rewrite(base, lambda text: text.replace("/month", "/year"))
        clean = gate_flags(platform, base, brief, facts)
        result = gate_flags(platform, changed, brief, facts)
        tested[platform] += 1
        clean_flagged[platform] += int(clean["flagged"])
        altered_flagged[platform] += int(result["flagged"])
        validation_failed[platform] += int(result["validation_failed"])
        review_flagged[platform] += int(result["review_flagged"])
    print(json.dumps({
        "perturbation": "/month to /year; all other text unchanged",
        "total": sum(tested.values()),
        "by_platform": {
            platform: {
                "tested": count,
                "clean_flagged": clean_flagged[platform],
                "mutations_flagged": altered_flagged[platform],
                "validation_failed": validation_failed[platform],
                "review_flagged": review_flagged[platform],
            }
            for platform, count in sorted(tested.items())
        },
    }, indent=2))


if __name__ == "__main__":
    main()
