"""Build a clearly labeled local acceptance database; it never calls Groq."""
from pathlib import Path
import os
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["GROQ_API_KEY"] = ""
os.environ["XAI_API_KEY"] = ""
import app


db_path = ROOT / "instance" / "review-acceptance.sqlite3"
db_path.parent.mkdir(parents=True, exist_ok=True)
if db_path.exists():
    db_path.unlink()
app.DATABASE_PATH = db_path
app.import_sources()
client = app.app.test_client()
with client.session_transaction() as session:
    session["training_role"] = "manager"


def analyze(case_id):
    response = client.post(f"/api/cases/{case_id}/analyze")
    if response.status_code != 200:
        raise RuntimeError(f"Analyze {case_id}: {response.status_code} {response.get_data(as_text=True)}")
    return response.get_json()


def decide(case_id, decision, reason=None):
    payload = {"mode": "confirm", "decision": decision}
    if reason:
        payload.update(mode="override", reason=reason)
    response = client.post(f"/api/cases/{case_id}/decision", json=payload)
    if response.status_code != 200:
        raise RuntimeError(f"Decision {case_id}: {response.status_code} {response.get_data(as_text=True)}")
    return response.get_json()


# Baseline analysis of the full queue. One clarification cycle is performed for RC-6014.
for case_id in [f"RC-{number}" for number in range(6001, 6017)]:
    analyze(case_id)

# Explicitly labeled training/acceptance actions, not operational customer decisions.
decide("RC-6001", "RETURN_APPROVED")
decide("RC-6002", "RETURN_DENIED")
decide("RC-6004", "RETURN_DENIED", "Учебный сценарий приёмки: менеджер оценил материалы ручной проверки.")
response = client.post("/api/cases/RC-6010/duplicate-decision", json={"action": "confirm_processed"})
if response.status_code != 200:
    raise RuntimeError(f"Duplicate confirmation: {response.status_code} {response.get_data(as_text=True)}")

response = client.post("/api/cases/RC-6014/client-reply", json={"text": "Комплект полный, все элементы на месте."})
if response.status_code != 200:
    raise RuntimeError(f"Client reply: {response.status_code} {response.get_data(as_text=True)}")
result = analyze("RC-6014")
if result["validated_route"] != "MANUAL_REVIEW":
    raise RuntimeError(f"RC-6014 follow-up expected MANUAL_REVIEW, got {result['validated_route']}")
decide("RC-6014", "RETURN_DENIED", "Учебный сценарий приёмки: комплект подтверждён, заявление о повреждении передано на решение менеджеру.")

# The last three cards also show their saved manager outcomes.
response = client.post("/api/cases/RC-6015/duplicate-decision", json={"action": "confirm_processed"})
if response.status_code != 200:
    raise RuntimeError(f"RC-6015 duplicate confirmation: {response.status_code} {response.get_data(as_text=True)}")
decide("RC-6016", "RETURN_APPROVED")

with app.connect_database() as db:
    counts = {
        table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("source_cases", "analyses", "manager_decisions", "authorizations")
    }
print(f"Acceptance database: {db_path}")
print(counts)
