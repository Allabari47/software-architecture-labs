"""Готовая первая редакция для показа UC-20. Все значения демонстрационные."""
import base64
import hashlib
import json
import secrets
from uuid import uuid4

from database import ROOT
from repository import AnalysisRepository
from session import owner_hash
from rules import DEMO_RULE_VERSION, RULEBOOKS, canonical

SAMPLE = ROOT / "sample"
THRESHOLDS = {"primary": 0.15, "field": 0.08}


def image_uri(data):
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def create_demo(database, now):
    token = secrets.token_urlsafe(32)
    analysis_id = uuid4().hex
    content = json.loads((SAMPLE / "predictions.json").read_text(encoding="utf-8"))
    frames = sorted(content["frames"], key=lambda f: f["id"])
    descriptions = sorted(content["descriptions"], key=lambda d: d["id"])
    image = (SAMPLE / "screen.png").read_bytes()
    header = {"analysis_id": analysis_id, "expires_at": now + 3600, "interface_type": "веб",
              "image_sha256": hashlib.sha256(image).hexdigest(), "image": image_uri(image),
              "attention_map": image_uri((SAMPLE / "attention.png").read_bytes()), "size": [480, 236],
              "release": {"id": "demo-1", "detector": "det-1", "attention": "att-1",
                          "affordances": "act-1", "preprocessing": "prep-1"}, "warnings": []}
    with database.transaction() as tx:
        tx.execute("INSERT INTO rule_set(version,thresholds) VALUES (%s,%s) ON CONFLICT(version) DO NOTHING",
                   (DEMO_RULE_VERSION, canonical(THRESHOLDS)))
        thresholds = json.loads(tx.execute("SELECT thresholds FROM rule_set WHERE version=%s", (DEMO_RULE_VERSION,)).fetchone()["thresholds"])
        tx.execute("INSERT INTO analysis(id,owner_hash,expires_at,rule_version,header) VALUES (%s,%s,%s,%s,%s)",
                   (analysis_id, owner_hash(token), header["expires_at"], DEMO_RULE_VERSION, canonical(header)))
        for item in frames:
            tx.execute("INSERT INTO frame(analysis_id,id,prediction) VALUES (%s,%s,%s)",
                       (analysis_id, item["id"], canonical({k: v for k, v in item.items() if k != "id"})))
        for item in descriptions:
            tx.execute("INSERT INTO description(analysis_id,id,details) VALUES (%s,%s,%s)",
                       (analysis_id, item["id"], canonical({k: v for k, v in item.items() if k != "id"})))
        report = RULEBOOKS[DEMO_RULE_VERSION].report(
            {**header, "rule_version": DEMO_RULE_VERSION}, frames, descriptions, [], thresholds, 1)
        AnalysisRepository(tx).save_revision(report)
    return analysis_id, token
