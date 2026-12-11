import json
import math
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .corpus import PLATFORMS
from .pipeline import conservative_claims, digest, slide_svg, validate_outputs


def now():
    return datetime.now(timezone.utc).isoformat()


def binding(campaign):
    return digest({key: campaign.get(key) for key in
                   ("id", "version", "brief", "facts", "method", "outputs", "assets", "account", "schedule")})


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as con:
            con.executescript('''
                CREATE TABLE IF NOT EXISTS campaigns (id TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, campaign_id TEXT, at TEXT, action TEXT, detail TEXT);
                CREATE TABLE IF NOT EXISTS deliveries (binding TEXT PRIMARY KEY, campaign_id TEXT, receipt TEXT);
                CREATE TABLE IF NOT EXISTS metrics (id INTEGER PRIMARY KEY, campaign_id TEXT, body TEXT);
            ''')

    @contextmanager
    def connect(self):
        con = sqlite3.connect(self.path, timeout=15)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            with con:
                yield con
        finally:
            con.close()

    def add(self, campaign):
        with self.connect() as con:
            con.execute("INSERT INTO campaigns VALUES (?,?)", (campaign["id"], json.dumps(campaign)))
            self._audit(con, campaign["id"], "created", campaign["run"])
        return campaign

    def _audit(self, con, cid, action, detail):
        con.execute("INSERT INTO audit(campaign_id,at,action,detail) VALUES (?,?,?,?)", (cid, now(), action, json.dumps(detail)))

    def get(self, cid, con=None):
        if con is None:
            with self.connect() as connection:
                return self.get(cid, connection)
        row = con.execute("SELECT body FROM campaigns WHERE id=?", (cid,)).fetchone()
        if not row:
            raise ValueError("Campaign not found")
        return json.loads(row[0])

    def list(self):
        with self.connect() as con:
            return [json.loads(r[0]) for r in con.execute("SELECT body FROM campaigns ORDER BY rowid DESC")]

    def audit(self, cid):
        self.get(cid)
        with self.connect() as con:
            return [{"at": r[0], "action": r[1], "detail": json.loads(r[2])} for r in
                    con.execute("SELECT at,action,detail FROM audit WHERE campaign_id=? ORDER BY id", (cid,))]

    def mutate(self, cid, version, action, data=None):
        data = data or {}
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            campaign = self.get(cid, con)
            if type(version) is not int or campaign["version"] != version:
                raise ValueError("Stale version: reload before changing this campaign")
            status = campaign["status"]
            if action == "edit":
                if status in ("scheduled", "published"):
                    raise ValueError("Cancel a scheduled campaign before editing; published campaigns are immutable")
                if "outputs" in data:
                    if not isinstance(data["outputs"], dict) or set(data["outputs"]) != set(PLATFORMS):
                        raise ValueError("All four platform outputs are required")
                    campaign["outputs"] = {
                        platform: {"text": output.get("text", ""), "segments": output.get("segments", []),
                                   "slides": output.get("slides", [])} if isinstance(output, dict) else output
                        for platform, output in data["outputs"].items()}
                if "account" in data:
                    if data["account"] != "mock-local":
                        raise ValueError("Only the local mock account is configured")
                    campaign["account"] = data["account"]
                if "schedule" in data:
                    if data["schedule"]:
                        scheduled = datetime.fromisoformat(data["schedule"])
                        if not scheduled.tzinfo or scheduled <= datetime.now(timezone.utc):
                            raise ValueError("Schedule must be a future timestamp with timezone")
                    campaign["schedule"] = data["schedule"]
                checks = validate_outputs(campaign["outputs"], campaign["brief"], campaign["facts"])
                if any(not c.get("schema") for c in checks.values()):
                    raise ValueError("Invalid output schema")
                campaign["assets"] = []
                for n, slide in enumerate(campaign["outputs"]["instagram"]["slides"], 1):
                    svg = slide_svg(slide["title"], slide["body"], n)
                    campaign["assets"].append({"asset_id": digest(svg), "filename": f"instagram-{n:02}.svg", "svg": svg})
                campaign["version"] += 1
                campaign["status"], campaign["approval"] = "draft", None
                campaign.pop("review", None)
            elif action == "validate":
                if status not in ("draft", "validated"):
                    raise ValueError("Validation is available only for drafts")
                checks = validate_outputs(campaign["outputs"], campaign["brief"], campaign["facts"])
                if not all(c["pass"] for c in checks.values()):
                    raise ValueError("Fix failed deterministic checks before validation")
                issues = list(dict.fromkeys(conservative_claims(campaign["outputs"], campaign["brief"], campaign["facts"])
                                            + campaign.get("critique_issues", [])))
                if data.get("source_reviewed") is not True:
                    raise ValueError("Human review of all claims, qualifiers, media, and cross-channel consistency is required")
                campaign["review"] = {"at": now(), "binding": binding(campaign), "issues_reviewed": issues,
                                      "note": str(data.get("note", ""))[:2000]}
                campaign["status"] = "validated"
            elif action == "approve":
                if status != "validated" or campaign.get("review", {}).get("binding") != binding(campaign):
                    raise ValueError("Validate this exact version before approval")
                campaign["approval"] = {"binding": binding(campaign), "at": now()}
                campaign["status"] = "approved"
            elif action == "schedule":
                if status != "approved" or campaign["approval"]["binding"] != binding(campaign):
                    raise ValueError("An exact-version approval is required")
                if not campaign["schedule"] or datetime.fromisoformat(campaign["schedule"]) <= datetime.now(timezone.utc):
                    raise ValueError("A future schedule must be set before approval")
                campaign["status"] = "scheduled"
            elif action == "cancel":
                if status not in ("approved", "scheduled"):
                    raise ValueError("Only approved or scheduled campaigns can be cancelled")
                campaign["status"], campaign["approval"] = "draft", None
                campaign.pop("review", None)
                campaign["version"] += 1
            else:
                raise ValueError("Unknown transition")
            campaign["checks"] = validate_outputs(campaign["outputs"], campaign["brief"], campaign["facts"])
            campaign["issues"] = list(dict.fromkeys(
                conservative_claims(campaign["outputs"], campaign["brief"], campaign["facts"])
                + campaign.get("critique_issues", [])))
            con.execute("UPDATE campaigns SET body=? WHERE id=?", (json.dumps(campaign), cid))
            self._audit(con, cid, action, {"version": campaign["version"], "status": campaign["status"]})
            return campaign

    def dispatch_due(self, timestamp=None):
        timestamp = timestamp or datetime.now(timezone.utc)
        receipts = []
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            for row in con.execute("SELECT body FROM campaigns").fetchall():
                campaign = json.loads(row[0])
                if campaign.get("status") != "scheduled":
                    continue
                try:
                    if datetime.fromisoformat(campaign["schedule"]) > timestamp:
                        continue
                    key = binding(campaign)
                    if campaign["approval"]["binding"] != key:
                        raise ValueError("Approval binding mismatch")
                    receipt = {"adapter": "mock", "published_at": timestamp.isoformat(), "delivery_id": key,
                               "external_publication": False, "platforms": list(campaign["outputs"])}
                    existing = con.execute("SELECT receipt FROM deliveries WHERE binding=?", (key,)).fetchone()
                    if existing:
                        receipt = json.loads(existing[0])
                    else:
                        con.execute("INSERT INTO deliveries VALUES (?,?,?)",
                                    (key, campaign["id"], json.dumps(receipt)))
                    campaign["status"] = "published"
                    campaign["receipt"] = receipt
                    con.execute("UPDATE campaigns SET body=? WHERE id=?", (json.dumps(campaign), campaign["id"]))
                    self._audit(con, campaign["id"], "mock-published", receipt)
                    receipts.append(receipt)
                except Exception as exc:
                    self._audit(con, campaign.get("id"), "dispatch-error",
                                {"error": f"{type(exc).__name__}: {exc}"})
        return receipts

    def import_metrics(self, cid, records):
        self.get(cid)
        if not isinstance(records, list) or len(records) > 1000:
            raise ValueError("Provide a list of up to 1000 metric records")
        for row in records:
            if not isinstance(row, dict):
                raise ValueError("Metric records must be objects")
            if row.get("platform") not in PLATFORMS:
                raise ValueError("Unknown platform")
            if not all(isinstance(row.get(k), str) and row[k].strip() for k in ("metric", "definition", "source", "period_start", "period_end")):
                raise ValueError("Metrics require definitions, sources, and date ranges")
            try:
                start = datetime.fromisoformat(row["period_start"]).date()
                end = datetime.fromisoformat(row["period_end"]).date()
            except ValueError:
                raise ValueError("Metric periods must be ISO dates") from None
            if end < start or isinstance(row.get("value"), bool) or not isinstance(row.get("value"), (int, float)) or not math.isfinite(row["value"]) or row["value"] < 0:
                raise ValueError("Invalid metric value or period")
        with self.connect() as con:
            for row in records:
                con.execute("INSERT INTO metrics(campaign_id,body) VALUES (?,?)", (cid, json.dumps(row)))
            self._audit(con, cid, "metrics-imported", {"count": len(records)})
        return self.metrics(cid)

    def metrics(self, cid):
        self.get(cid)
        with self.connect() as con:
            records = [json.loads(r[0]) for r in con.execute("SELECT body FROM metrics WHERE campaign_id=?", (cid,))]
        return {"records": records, "interpretation": "Descriptive account observations; timing, audience and distribution may confound outcomes.",
                "next_experiment": "Compare one messaging change within the same platform using randomized assignment and predefined outcomes."}
