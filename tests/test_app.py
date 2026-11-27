"""HTTP-level tests for the Flask check page."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app_module.create_app()
        cls.app.testing = True

    def setUp(self):
        self.client = self.app.test_client()

    def test_index_renders(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("治理提案票权核对", body)
        self.assertIn("snapshot-block", body)
        self.assertIn("deadline-block", body)

    def test_healthz(self):
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"ok": True})

    def test_sample_endpoint(self):
        payload = self.client.get("/api/sample").get_json()
        self.assertEqual(len(payload["records"]), 45)

    def test_tally_with_sample_records(self):
        sample = self.client.get("/api/sample").get_json()
        response = self.client.post(
            "/api/tally",
            json={
                "records": sample["records"],
                "snapshot_block": 5,
                "deadline_block": 9,
            },
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["totals"], {"for": 360, "against": 490, "not_counted": 3635})
        self.assertEqual(data["total_power"], 4485)
        self.assertEqual(data["holders"]["heidi"]["beneficiary"], "judy")
        self.assertEqual(
            [hop["address"] for hop in data["holders"]["heidi"]["path"]],
            ["heidi", "ivan", "judy"],
        )

    def test_tally_with_explicit_records(self):
        payload = {
            "records": [
                {"block": 1, "kind": "balance", "address": "a", "amount": 10},
                {"block": 2, "kind": "vote", "address": "a", "choice": "against"},
            ],
            "snapshot_block": 1,
            "deadline_block": 2,
        }
        data = self.client.post("/api/tally", json=payload).get_json()
        self.assertEqual(data["totals"], {"for": 0, "against": 10, "not_counted": 0})

    def test_tally_rejects_bare_array(self):
        body = [{"block": 1, "kind": "balance", "address": "a", "amount": 3}]
        response = self.client.post("/api/tally", json=body)
        self.assertEqual(response.status_code, 400)

    def test_tally_rejects_bad_ledger(self):
        payload = {
            "records": [{"block": 1, "kind": "balance", "address": "a", "amount": -5}],
            "snapshot_block": 1,
            "deadline_block": 2,
        }
        response = self.client.post("/api/tally", json=payload)
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.get_json())

    def test_tally_requires_records(self):
        response = self.client.post(
            "/api/tally", json={"snapshot_block": 5, "deadline_block": 9}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("records", response.get_json()["error"])

    def test_tally_rejects_inverted_window(self):
        response = self.client.post(
            "/api/tally",
            json={"records": [], "snapshot_block": 9, "deadline_block": 5},
        )
        self.assertEqual(response.status_code, 400)

    def test_tally_rejects_bad_block(self):
        response = self.client.post(
            "/api/tally",
            json={"records": [], "snapshot_block": "abc", "deadline_block": 5},
        )
        self.assertEqual(response.status_code, 400)

    def test_tally_rejects_non_json(self):
        response = self.client.post("/api/tally", data="not json",
                                    content_type="text/plain")
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
