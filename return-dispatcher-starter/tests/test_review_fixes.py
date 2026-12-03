"""Regression and acceptance checks for the examiner's review findings."""
import json
import os
import tempfile
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR))
import app


EXPECTED_ROUTES = {
    "RC-6001": "RECOMMEND_APPROVE",
    "RC-6002": "RECOMMEND_DENY",
    "RC-6003": "NEED_MORE_INFORMATION",
    "RC-6004": "MANUAL_REVIEW",
    "RC-6005": "DUPLICATE_OR_PROCESSED",
    "RC-6006": "RECOMMEND_APPROVE",
    "RC-6007": "RECOMMEND_APPROVE",
    "RC-6008": "RECOMMEND_APPROVE",
    "RC-6009": "RECOMMEND_DENY",
    "RC-6010": "DUPLICATE_OR_PROCESSED",
    "RC-6011": "RECOMMEND_DENY",
    "RC-6012": "MANUAL_REVIEW",
    "RC-6013": "RECOMMEND_DENY",
    "RC-6014": "NEED_MORE_INFORMATION",
    "RC-6015": "DUPLICATE_OR_PROCESSED",
    "RC-6016": "RECOMMEND_APPROVE",
}


class ReviewWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="return-dispatcher-review-")
        self.original_db = app.DATABASE_PATH
        app.DATABASE_PATH = Path(self.temp_dir.name) / "review.sqlite3"
        self.client = app.app.test_client()
        with self.client.session_transaction() as session:
            session["training_role"] = "manager"
        self.env_patch = patch.dict(os.environ, {"GROQ_API_KEY": "", "XAI_API_KEY": ""})
        self.env_patch.start()
        app.import_sources()

    def tearDown(self):
        self.env_patch.stop()
        app.DATABASE_PATH = self.original_db
        self.temp_dir.cleanup()

    def analyze(self, case_id):
        response = self.client.post(f"/api/cases/{case_id}/analyze")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def state(self, case_id):
        with app.connect_database() as db:
            row = db.execute("SELECT state FROM case_states WHERE case_id=?", (case_id,)).fetchone()
        return row["state"]

    def make_valid_proposal(self, case, order, history, replies, policies, candidate):
        details = {"recommendation_summary": "", "manager_confirmation_required": False,
                   "questions": [], "handoff_reason": "", "uncertainty_summary": "", "matched_history": []}
        details.update(candidate["route_details"])
        details["matched_history"] = [
            {"record_id": item["record_id"], "basis": item.get("summary", "Совпадение с историей заказа")}
            for item in candidate["route_details"].get("matched_history", [])
        ]
        return {
            "schema_version": "1.0", "case_id": case["case_id"],
            "proposed_route": candidate["validated_route"],
            "facts": [{**fact, "value": json.dumps(fact["value"], ensure_ascii=False) if isinstance(fact["value"], (dict, list)) else str(fact["value"])} for fact in candidate["facts"]],
            "rules_applied": candidate["rules_applied"],
            "missing_information": candidate["missing_information"],
            "uncertainties": [{"code": item.get("field", "UNCERTAINTY"), "summary": item["summary"], "evidence_refs": []} for item in candidate["uncertainties"]],
            "stop_reason": candidate["stop_reason"], "route_details": details,
            "drafts": {"customer": "Нейтральный проверенный текст для клиента.", "manager": "Проверенное объяснение для менеджера."},
        }

    def proposal_for(self, case_id, draft_customer=None, draft_manager=None, alter_fact=False):
        def make(case, order, history, replies, policies, candidate):
            proposal = self.make_valid_proposal(case, order, history, replies, policies, candidate)
            if draft_customer is not None:
                proposal["drafts"]["customer"] = draft_customer
            if draft_manager is not None:
                proposal["drafts"]["manager"] = draft_manager
            if alter_fact:
                proposal["facts"][0]["value"] = "999999"
            return proposal
        return make

    def test_all_sixteen_routes_and_rc6014_only_asks_about_kit(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "", "XAI_API_KEY": ""}):
            for case_id, expected in EXPECTED_ROUTES.items():
                result = self.analyze(case_id)
                self.assertEqual(result["validated_route"], expected, case_id)
                if case_id == "RC-6014":
                    rc6014 = result
        analysis = rc6014
        self.assertEqual(analysis["validated_route"], "NEED_MORE_INFORMATION")
        self.assertEqual([item["fact"] for item in analysis["missing_information"]], ["kit_complete"])
        self.assertEqual(len(analysis["route_details"]["questions"]), 1)

    def test_validated_model_drafts_reach_manager_and_client_projection(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-only"}):
            with patch.object(app, "request_groq_proposal", side_effect=self.proposal_for("RC-6001")):
                result = self.analyze("RC-6001")
        self.assertEqual(result["validation"]["model_proposal_status"], "REFERENCE_CHECKED")
        self.assertEqual(result["drafts"]["customer"], "Нейтральный проверенный текст для клиента.")
        self.assertEqual(result["drafts"]["manager"], "Проверенное объяснение для менеджера.")
        self.assertEqual(result["validation"]["drafts_source"], "validated_groq")
        with self.client.session_transaction() as session:
            session["training_role"] = "client"
            session["selected_case_id"] = "RC-6001"
        projection = self.client.get("/api/cases/RC-6001/context").get_json()
        self.assertEqual(projection["customer_draft"], "Нейтральный проверенный текст для клиента.")
        self.assertNotIn("manager", json.dumps(projection, ensure_ascii=False))
        denied = self.client.post("/api/cases/RC-6001/decision", json={"mode": "confirm", "decision": "RETURN_APPROVED"})
        self.assertEqual(denied.status_code, 403)

    def test_unverified_fact_and_customer_outcome_promise_are_rejected(self):
        for case_id, kwargs, expected_error in (
            ("RC-6001", {"alter_fact": True}, "FACT_VALUE_MISMATCH"),
            ("RC-6002", {"draft_customer": "Мы гарантируем, что вам вернут деньги."}, "CUSTOMER_DRAFT_PROMISES_OUTCOME"),
            ("RC-6006", {"draft_manager": "Менеджеру: возврат точно одобрим."}, "MANAGER_DRAFT_PROMISES_OUTCOME"),
        ):
            with patch.dict(os.environ, {"GROQ_API_KEY": "test-only"}):
                factory = self.proposal_for(case_id, **kwargs)
                with patch.object(app, "request_groq_proposal", side_effect=factory):
                    result = self.analyze(case_id)
            self.assertEqual(result["validation"]["model_proposal_status"], "REJECTED_MANUAL_REVIEW")
            self.assertTrue(any(expected_error in error for error in result["validation"]["errors"]))
            self.assertEqual(self.state(case_id), "OPEN")

    def test_manager_approval_denial_manual_duplicate_and_clarification_cycle(self):
        self.analyze("RC-6001")
        approved = self.client.post("/api/cases/RC-6001/decision", json={"mode": "confirm", "decision": "RETURN_APPROVED"})
        self.assertEqual(approved.status_code, 200)
        self.assertTrue(approved.get_json()["authorization"]["authorization_reference"].startswith("EDU-RA-"))
        self.assertEqual(self.client.post("/api/cases/RC-6001/decision", json={"mode": "confirm", "decision": "RETURN_APPROVED"}).status_code, 409)

        self.analyze("RC-6002")
        denied = self.client.post("/api/cases/RC-6002/decision", json={"mode": "confirm", "decision": "RETURN_DENIED"})
        self.assertEqual(denied.status_code, 200)
        self.assertIsNone(denied.get_json()["authorization"])

        self.analyze("RC-6004")
        manual = self.client.post("/api/cases/RC-6004/decision", json={"mode": "override", "decision": "RETURN_DENIED", "reason": "Учебная проверка: менеджер оценил материалы дела."})
        self.assertEqual(manual.status_code, 200)
        self.assertIsNone(manual.get_json()["authorization"])

        self.analyze("RC-6010")
        duplicate = self.client.post("/api/cases/RC-6010/duplicate-decision", json={"action": "confirm_processed"})
        self.assertEqual(duplicate.status_code, 200)
        self.assertIsNone(duplicate.get_json()["authorization"])

        self.analyze("RC-6014")
        self.assertEqual(self.state("RC-6014"), "WAITING_FOR_CLIENT")
        reply = self.client.post("/api/cases/RC-6014/client-reply", json={"text": "Комплект полный, все элементы на месте."})
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(self.state("RC-6014"), "OPEN")
        second_analysis = self.analyze("RC-6014")
        self.assertEqual(second_analysis["validated_route"], "MANUAL_REVIEW")
        self.assertEqual(self.state("RC-6014"), "MANUAL_REVIEW")
        resolution = self.client.post("/api/cases/RC-6014/decision", json={"mode": "override", "decision": "RETURN_DENIED", "reason": "Учебная проверка цикла уточнения."})
        self.assertEqual(resolution.status_code, 200)
        self.assertIsNone(resolution.get_json()["authorization"])

        with app.connect_database() as db:
            decisions = db.execute("SELECT case_id, decision FROM manager_decisions ORDER BY decision_id").fetchall()
            authorizations = db.execute("SELECT case_id FROM authorizations ORDER BY authorization_id").fetchall()
        self.assertEqual({row["case_id"] for row in decisions}, {"RC-6001", "RC-6002", "RC-6004", "RC-6010", "RC-6014"})
        self.assertEqual([row["case_id"] for row in authorizations], ["RC-6001"])


if __name__ == "__main__":
    unittest.main()
