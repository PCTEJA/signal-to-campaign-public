import hashlib
import json
import math
import re
from collections import Counter
from datetime import date
from pathlib import Path

PLATFORMS = ("linkedin", "x", "instagram", "facebook")
METHODS = ("B1", "B2", "P", "no-ranking", "no-verification", "budget-control")
ROOT = Path(__file__).resolve().parent.parent


def read_jsonl(path):
    with Path(path).open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def build_demo(directory=ROOT / "data"):
    directory = Path(directory)
    products, evidence, briefs, gold = [], [], [], []
    names = ["TaskHarbor", "NoteGarden", "InvoiceNest", "FormTrail", "DeskOrbit", "FileBridge",
             "CalendarFlow", "ClientDock", "StockPath", "TimeCanvas", "ReviewLoop", "ProjectCove"]
    features = ["task reminders", "shared notebooks", "invoice exports", "form templates", "ticket queues",
                "file version history", "one-way Google Calendar sync", "client workspaces", "stock alerts",
                "time reports", "review requests", "project milestones"]
    themes = ["setup", "pricing", "workflow", "limits", "getting started"]
    for i, (name, feature) in enumerate(zip(names, features), 1):
        pid = f"P{i:02}"
        price = 12 if i == 7 else 5 + i
        facts = [f"{name} supports {feature}.", f"{feature.capitalize()} requires Pro at USD {price}/month."]
        fids = [f"{pid}-F01", f"{pid}-F02"]
        products.append({"product_id": pid, "name": name, "synthetic": True,
                         "split": "dev" if i <= 4 else "test", "facts": dict(zip(fids, facts)),
                         "brand_rules": {"tone": "clear, helpful, specific", "prohibited": ["guaranteed", "best in the world", "free on every plan"]}})
        evidence.append({"source_id": f"{pid}-S01", "product_id": pid, "type": "product",
                         "text": " ".join(facts), "source_uri": f"synthetic://{pid}/approved-facts",
                         "captured_at": "2026-09-01", "permission": "project-authored fictional fixture", "synthetic": True,
                         "theme": "product", "fact_ids": fids})
        for j, theme in enumerate(themes):
            for k in range(j % 3 + 1):
                evidence.append({"source_id": f"{pid}-Q{j}{k}", "product_id": pid, "type": "audience",
                                 "text": f"How does {feature} help with {theme} for workflow {k + 1}?",
                                 "source_uri": f"synthetic://{pid}/questions/{j}/{k}", "captured_at": "2026-09-01",
                                 "permission": "project-authored fictional fixture", "synthetic": True, "theme": theme})
            evidence.append({"source_id": f"{pid}-H{j}", "product_id": pid, "type": "history",
                             "text": f"An earlier {theme} guide for {name}.", "theme": themes[j % 2],
                             "source_uri": f"synthetic://{pid}/history/{j}", "captured_at": "2026-08-15",
                             "permission": "project-authored fictional fixture", "synthetic": True})
            bid = f"B{(i-1)*5+j+1:03}"
            briefs.append({"brief_id": bid, "product_id": pid, "split": "dev" if i <= 4 else "test",
                           "idea": f"Introduce {feature}: {theme}", "audience": "freelance designers",
                           "goal": "qualified product visits", "CTA": "Explore the product",
                           "cta_url": f"https://example.com/{name.lower()}", "fact_ids": fids,
                           "brand_rules": products[-1]["brand_rules"], "cutoff_date": "2026-09-17"})
            for platform in PLATFORMS:
                for fid, fact in zip(fids, facts):
                    gold.append({"brief_id": bid, "platform": platform, "fact_id": fid,
                                 "canonical_fact": fact, "supporting_source_ids": [f"{pid}-S01"]})
    for name, rows in (("products", products), ("evidence", evidence), ("briefs", briefs), ("gold_facts", gold)):
        write_jsonl(directory / f"{name}.jsonl", rows)
    return {"products": len(products), "briefs": len(briefs), "evidence": len(evidence), "gold_facts": len(gold)}


class Corpus:
    def __init__(self, directory=ROOT / "data"):
        self.directory = Path(directory)
        self.products = read_jsonl(self.directory / "products.jsonl")
        self.evidence = read_jsonl(self.directory / "evidence.jsonl")
        self.briefs = read_jsonl(self.directory / "briefs.jsonl")
        self.gold = read_jsonl(self.directory / "gold_facts.jsonl")
        for rows, key in ((self.products, "product_id"), (self.evidence, "source_id"), (self.briefs, "brief_id")):
            if len({r[key] for r in rows}) != len(rows):
                raise ValueError(f"Duplicate {key}")
        pids = {p["product_id"] for p in self.products}
        for row in self.evidence + self.briefs:
            if row["product_id"] not in pids:
                raise ValueError("Unknown product")
        for row in self.evidence:
            date.fromisoformat(row["captured_at"])
            if not row.get("permission") or not row.get("source_uri") or not isinstance(row.get("synthetic"), bool):
                raise ValueError("Evidence needs permission, provenance, and synthetic status")
        products = {p["product_id"]: p for p in self.products}
        for product in self.products:
            splits = {b["split"] for b in self.briefs if b["product_id"] == product["product_id"]}
            if len(splits) > 1 or (splits and splits != {product["split"]}):
                raise ValueError("Product leakage across splits")
        brief_ids = {b["brief_id"] for b in self.briefs}
        for brief in self.briefs:
            date.fromisoformat(brief["cutoff_date"])
            if not brief["fact_ids"] or any(fid not in products[brief["product_id"]]["facts"]
                                            for fid in brief["fact_ids"]):
                raise ValueError("Brief facts must exist on its product")
        gold_keys = [(g["brief_id"], g["platform"], g["fact_id"]) for g in self.gold]
        if len(set(gold_keys)) != len(gold_keys):
            raise ValueError("Duplicate gold fact rows")
        for gold in self.gold:
            brief = next((b for b in self.briefs if b["brief_id"] == gold["brief_id"]), None)
            if brief is None or gold["platform"] not in PLATFORMS or gold["fact_id"] not in brief["fact_ids"]:
                raise ValueError("Gold facts must reference a brief fact and platform")

    def brief(self, bid):
        return next(b for b in self.briefs if b["brief_id"] == bid)

    def product(self, pid):
        return next(p for p in self.products if p["product_id"] == pid)

    def packet(self, brief):
        return [e for e in self.evidence if e["product_id"] == brief["product_id"]
                and e["captured_at"] <= brief["cutoff_date"]]

    def digest(self):
        return hashlib.sha256(json.dumps([self.products, self.evidence, self.briefs, self.gold], sort_keys=True).encode()).hexdigest()


def tokens(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def cosine(a, b):
    ca, cb = Counter(tokens(a)), Counter(tokens(b))
    denominator = math.sqrt(sum(v*v for v in ca.values()) * sum(v*v for v in cb.values()))
    return sum(v * cb[k] for k, v in ca.items()) / denominator if denominator else 0.0


class Retriever:
    def __init__(self, embedding_model=None):
        self.model_name = embedding_model
        self.model = None
        if embedding_model:
            from sentence_transformers import SentenceTransformer
            self.model = SentenceTransformer(embedding_model)

    def similarities(self, query, texts):
        if not texts:
            return []
        if self.model:
            matrix = self.model.encode([query] + texts, normalize_embeddings=True)
            return [max(0.0, min(1.0, float(matrix[0] @ vector))) for vector in matrix[1:]]
        return [cosine(query, text) for text in texts]

    def retrieve(self, query, packet, limit=12):
        if limit < 1:
            raise ValueError("Retrieval limit must be positive")
        semantic = self.similarities(query, [p["text"] for p in packet])
        query_words = set(tokens(query))
        scored = []
        for row, similarity in zip(packet, semantic):
            keyword = len(query_words & set(tokens(row["text"]))) / max(1, len(query_words))
            scored.append(dict(row, retrieval_score=0.5 * keyword + 0.5 * similarity))
        return [row for row in sorted(scored, key=lambda row: (-row["retrieval_score"], row["source_id"]))
                if row["retrieval_score"] > 0][:limit]

    def opportunities(self, brief, packet):
        questions = {" ".join(tokens(e["text"])): e for e in packet if e["type"] == "audience"}
        history = list({" ".join(tokens(e["text"])): e for e in packet if e["type"] == "history"}.values())
        if not questions or not history:
            return {"abstained": True, "reason": "Provide audience questions and dated brand history before gap scoring.", "angles": []}
        counts = Counter(e["theme"] for e in questions.values())
        angles = []
        for theme, count in counts.items():
            rows = [e for e in questions.values() if e["theme"] == theme]
            relevance = max(self.similarities(brief["idea"], [e["text"] for e in rows]))
            demand = count / max(counts.values())
            coverage = sum(e["theme"] == theme for e in history) / len(history)
            age = min((date.fromisoformat(brief["cutoff_date"]) - date.fromisoformat(e["captured_at"])).days for e in rows)
            freshness = math.exp(-max(0, age) / 90)
            angles.append({"theme": theme, "R": relevance, "D": demand, "C": coverage, "F": freshness,
                           "score": 0.4*relevance + 0.3*demand + 0.2*(1-coverage) + 0.1*freshness,
                           "source_ids": [e["source_id"] for e in rows], "examples": [e["text"] for e in rows]})
        return {"abstained": False, "angles": sorted(angles, key=lambda a: (-a["score"], a["theme"])),
                "limitation": f"Heuristic ranking from {len(questions)} distinct questions and {len(history)} sampled posts; not market-demand evidence."}
