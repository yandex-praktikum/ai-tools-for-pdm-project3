from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import create_app
from model_api import DEFAULT_MODEL, DEFAULT_YANDEX_MODEL, ModelError, YANDEX_ENDPOINT, fetch_proposal
from policy import APPROVE, DENY, MANUAL, MORE

EXPECTED = json.loads(Path(__file__).with_name("expected-routes.json").read_text(encoding="utf-8"))


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        self.app = create_app({"TESTING": True, "DATABASE": self.database, "MODE": "offline"})
        self.client = self.app.test_client()
        self.manager = self.app.test_client()
        self.assertEqual(self.manager.post("/api/session", json={"role": "manager"}).status_code, 200)

    def case(self, case_id="RC-6001", *, client=None):
        response = (client or self.manager).get(f"/api/cases/{case_id}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def analyze(self, case_id="RC-6001"):
        case = self.case(case_id)
        response = self.manager.post(f"/api/cases/{case_id}/analyze", json={"revision": case["revision"]})
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def decide(self, case, route, note=""):
        return self.manager.post(f"/api/cases/{case['id']}/decision", json={
            "revision": case["revision"], "decision": route, "note": note,
        })

    def test_all_16_routes_and_permissions(self):
        self.assertEqual(len(self.manager.get("/api/cases").get_json()), 16)
        approvals = set()
        for case_id, expected in EXPECTED.items():
            with self.subTest(case=case_id):
                case = self.analyze(case_id)
                analysis = case["analysis"]
                self.assertEqual(analysis["route"], expected)
                self.assertIsNone(case["authorization"])
                self.assertEqual(analysis["order_number"], case["order_number"])
                self.assertTrue(analysis["items"])
                self.assertTrue(set(analysis["rule_ids"]) <= case["rules"].keys())
                self.assertTrue(analysis["client_draft"] and analysis["manager_draft"])
                self.assertNotEqual(analysis["client_draft"], analysis["manager_draft"])
                response = self.decide(case, expected)
                self.assertEqual(response.status_code, 200)
                reviewed = response.get_json()
                self.assertEqual(reviewed["decision"], expected)
                self.assertEqual(bool(reviewed["authorization"]), expected == APPROVE)
                self.assertEqual(reviewed["audit"][-1]["details"]["decision"], expected)
                if expected == APPROVE:
                    approvals.add(case_id)
        self.assertEqual(len(approvals), 5)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual({row[0] for row in connection.execute("SELECT case_id FROM authorizations")}, approvals)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM authorized_items").fetchone()[0], 6)

    def test_client_projection_and_wrong_role(self):
        case = self.case()
        self.assertEqual(self.client.post("/api/cases/RC-6001/analyze", json={"revision": case["revision"]}).status_code, 403)
        self.assertEqual(self.decide(case, APPROVE).status_code, 409)
        analyzed = self.analyze()
        for field in ("analysis", "decision", "audit", "rules", "available_decisions", "decision_note", "order", "history"):
            self.assertNotIn(field, self.case(client=self.client))
        self.assertEqual(self.case(client=self.client)["state"], "OPEN")
        self.assertIsNone(self.case(client=self.client)["public_reply"])
        request = {"revision": analyzed["revision"], "decision": APPROVE}
        self.assertEqual(self.client.post("/api/cases/RC-6001/decision", json=request).status_code, 403)
        self.assertEqual(self.manager.post("/api/cases/RC-6001/decision", json=request).status_code, 200)
        self.assertEqual(self.manager.post("/api/cases/RC-6001/decision", json=request).status_code, 409)
        self.assertEqual(self.case(client=self.client)["authorization"]["reference"], "RA-DEMO-6001")

    def test_manager_override_and_duplicate_block(self):
        duplicate = self.analyze("RC-6015")
        self.assertEqual(duplicate["analysis"]["duplicate_ids"], ["RH-5901"])
        self.assertEqual(self.decide(duplicate, APPROVE).status_code, 422)
        case = self.analyze()
        self.assertEqual(self.decide(case, DENY).status_code, 422)
        denied = self.decide(case, DENY, "Учебная проверка изменения решения.").get_json()
        self.assertEqual(denied["state"], "DENIED")
        self.assertIsNone(denied["authorization"])
        self.assertTrue(denied["audit"][-1]["details"]["overridden"])

    def test_clarification_persists_and_gets_analyzed_again(self):
        case = self.analyze("RC-6014")
        self.assertEqual(case["analysis"]["missing"], ["complete"])
        self.assertEqual(case["analysis"]["duplicate_ids"], [])
        reviewed = self.decide(case, MORE).get_json()
        data = {"message": "Комплект полный, все элементы на месте.", "revision": reviewed["revision"]}
        self.assertEqual(self.manager.post("/api/cases/RC-6014/clarify", json=data).status_code, 403)
        response = self.client.post("/api/cases/RC-6014/clarify", json=data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["state"], "OPEN")
        self.assertEqual(self.analyze("RC-6014")["analysis"]["route"], MANUAL)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM analyses").fetchone()[0], 2)

    def test_boundary_and_multiline_order(self):
        case = self.analyze("RC-6016")
        self.assertEqual(case["analysis"]["days"], 14)
        self.assertEqual([item["line_id"] for item in case["analysis"]["items"]], ["1", "2"])
        self.assertEqual(case["analysis"]["route"], APPROVE)

    def test_counterfactual_content_overrules_case_identifier(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE messages SET body=? WHERE case_id=?",
                               ("Рубашка велика. Носила её в офис. Ярлыки на месте, комплект полный.", "RC-6001"))
        self.assertEqual(self.analyze()["analysis"]["route"], DENY)

    def test_apparel_damage_requires_manual_review_without_authorization(self):
        for phrase in ("На ткани есть дырка", "На рукаве есть повреждение"):
            with self.subTest(phrase=phrase):
                result = self.app.test_cli_runner().invoke(args=["reset-data", "--yes"])
                self.assertEqual(result.exit_code, 0)
                with closing(sqlite3.connect(self.database)) as connection, connection:
                    connection.execute("UPDATE messages SET body = body || ? WHERE case_id = ?",
                                       (f" {phrase}.", "RC-6001"))

                case = self.analyze()
                analysis = case["analysis"]
                self.assertEqual(analysis["route"], MANUAL)
                self.assertIn("повреждении", analysis["explanation"])
                self.assertEqual(analysis["facts"]["damage"]["quote"], f"{phrase}.")
                self.assertIn("C-4", analysis["rule_ids"])
                self.assertEqual(self.decide(case, APPROVE).status_code, 422)
                reviewed = self.decide(case, MANUAL)
                self.assertEqual(reviewed.status_code, 200)
                self.assertIsNone(reviewed.get_json()["authorization"])
                with closing(sqlite3.connect(self.database)) as connection:
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM authorizations").fetchone()[0], 0)

    def test_negated_apparel_damage_preserves_approval(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE messages SET body = body || ? WHERE case_id = ?",
                               (" На ткани дырок нет.", "RC-6001"))
        analysis = self.analyze()["analysis"]
        self.assertEqual(analysis["route"], APPROVE)
        self.assertNotIn("damage", analysis["facts"])

    def test_valid_openai_response_remains_advisory(self):
        self.app.config.update(MODE="openai", MODEL_KEY="test-value", MODEL=DEFAULT_MODEL)

        def propose(context, schema, key, model, *, folder=None):
            self.assertEqual(key, "test-value")
            self.assertNotIn("test-value", str(context))
            self.assertIn("P-1", context["rules"])
            self.assertEqual(schema["properties"]["line_ids"]["items"]["enum"], ["1"])
            self.assertNotIn("Елена Морозова", str(context))
            return {
                "route": APPROVE, "line_ids": ["1"], "rule_ids": ["P-1", "C-1"],
                "evidence_ids": list(context["evidence_options"]),
                "manager_draft": "Срок соблюдён, ярлыки на месте, комплект сохранён.",
                "client_variant": "B",
            }

        with patch("model_api.fetch_proposal", side_effect=propose) as call:
            case = self.analyze()
        call.assert_called_once()
        self.assertEqual(case["analysis"]["source"], "openai")
        self.assertEqual(len(case["analysis"]["model_evidence"]), 3)
        self.assertIsNone(case["authorization"])
        self.assertEqual(self.case(client=self.client)["state"], "OPEN")

    def test_invalid_model_route_takes_server_route(self):
        self.app.config.update(MODE="openai", MODEL_KEY="test-value")
        candidate = {"route": APPROVE, "line_ids": ["1"], "rule_ids": ["C-5"], "evidence_ids": [],
                     "manager_draft": "Пример ответа модели.", "client_variant": "A"}
        with patch("model_api.fetch_proposal", return_value=candidate):
            case = self.analyze("RC-6015")
        self.assertEqual(case["analysis"]["source"], "model_rejected")
        self.assertEqual(case["analysis"]["model_check"], "route")
        self.assertEqual(self.decide(case, APPROVE).status_code, 422)

    def test_yandex_responses_request_uses_folder_and_schema(self):
        response = {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": '{"route":"MANUAL_REVIEW"}'}]},
        ]}
        with patch("model_api.urlopen", return_value=BytesIO(json.dumps(response).encode())) as raw_call:
            proposal = fetch_proposal({"messages": ["Письмо из учебного дела."]}, {"type": "object"},
                                      "test-value", DEFAULT_YANDEX_MODEL, folder="test-folder")
        request = raw_call.call_args.args[0]
        self.assertEqual(request.full_url, YANDEX_ENDPOINT)
        self.assertEqual(request.get_header("Authorization"), "Api-Key test-value")
        self.assertEqual(request.get_header("Openai-project"), "test-folder")
        self.assertEqual(request.get_header("X-data-logging-enabled"), "false")
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], f"gpt://test-folder/{DEFAULT_YANDEX_MODEL}")
        self.assertEqual(payload["text"]["format"]["type"], "json_schema")
        self.assertIs(payload["store"], False)
        self.assertNotIn("test-value", str(payload))
        self.assertEqual(proposal["route"], MANUAL)

    def test_conflicting_model_note_uses_server_explanation(self):
        self.app.config.update(MODE="yandex", MODEL_KEY="test-value", MODEL_FOLDER="test-folder")
        candidate = {"route": DENY, "line_ids": ["1"], "rule_ids": ["C-6"], "evidence_ids": ["E2"],
                     "manager_draft": "Товар соответствует условиям возврата.",
                     "client_variant": "B"}
        with patch("model_api.fetch_proposal", return_value=candidate):
            case = self.analyze("RC-6011")
        analysis = case["analysis"]
        self.assertEqual(analysis["source"], "yandex")
        self.assertEqual(analysis["model_check"], "accepted_with_note_fallback")
        self.assertEqual(analysis["manager_draft"], analysis["explanation"])
        self.assertTrue(analysis["model_evidence"])

    def test_unsupported_size_comparison_is_excluded_from_manager_note(self):
        self.app.config.update(MODE="yandex", MODEL_KEY="test-value", MODEL_FOLDER="test-folder")
        candidate = {"route": APPROVE, "line_ids": ["1", "2"], "rule_ids": ["P-1", "C-3"],
                     "evidence_ids": ["E2"], "client_variant": "A",
                     "manager_draft": "Ширина полки оказалась меньше свободного места в нише."}
        with patch("model_api.fetch_proposal", return_value=candidate):
            analysis = self.analyze("RC-6016")["analysis"]
        self.assertEqual(analysis["model_check"], "accepted_with_note_fallback")
        self.assertIn("14-й день", analysis["manager_draft"])

    def test_api_failure_leaves_case_open(self):
        self.app.config.update(MODE="openai", MODEL_KEY="test-value")
        before = self.case()
        with patch("model_api.fetch_proposal", side_effect=ModelError("Сервис временно недоступен.")):
            response = self.manager.post("/api/cases/RC-6001/analyze", json={"revision": before["revision"]})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.case()["revision"], before["revision"])
        self.assertIsNone(self.case()["analysis"])

    def test_reset_restores_data_and_invalidates_old_revision(self):
        analyzed = self.analyze()
        self.assertEqual(self.decide(analyzed, APPROVE).status_code, 200)
        self.assertEqual(self.app.test_cli_runner().invoke(args=["reset-data", "--yes"]).exit_code, 0)
        restored = self.case()
        self.assertEqual(restored["state"], "OPEN")
        self.assertIsNone(restored["authorization"])
        self.assertNotEqual(restored["revision"], analyzed["revision"])
        self.assertEqual(len(restored["audit"]), 1)


if __name__ == "__main__":
    unittest.main()
