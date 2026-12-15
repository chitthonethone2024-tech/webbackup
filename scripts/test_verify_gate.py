"""Direct access without robot verification, using a synthetic local store."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web_app
import config_store
import db


class VerifyGateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        env = patch.dict("os.environ", {"MONGO_URI": "", "VERCEL": "0", "MAINTENANCE_MODE": "0"})
        env.start(); self.addCleanup(env.stop)
        for target, value in (
            ("db.LocalWebDB._DIR", root),
            ("config_store._CONFIG_FILE", root / "config.json"),
            ("config_store._cache", None),
            ("app.is_configured", lambda: True),
            ("app._owner_id", lambda: 0),
            ("app._cfg", lambda key, default="": default),
        ):
            p = patch(target, value); p.start(); self.addCleanup(p.stop)
        self.store = db.LocalWebDB()
        store_patch = patch("db._db", self.store)
        store_patch.start(); self.addCleanup(store_patch.stop)
        self.store.ensure_user(42, "Collector", "")
        self.store.set_clean_show(True)
        self.store.add_char(42, {"id": "one", "name": "Card", "rarity": "⚪ Common"})
        self.client = web_app.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=42, first_name="Collector", csrf_token="synthetic-csrf")
        self.headers = {"X-CSRF-Token": "synthetic-csrf"}

    def test_active_pages_and_apis_do_not_require_verification(self):
        guest = web_app.app.test_client()
        self.assertEqual(guest.get("/").status_code, 200)
        self.assertEqual(guest.get("/api/wheel/prizes").status_code, 200)
        self.assertEqual(guest.get("/api/profile").status_code, 401)
        self.assertEqual(guest.get("/api/clean").status_code, 401)
        self.assertEqual(guest.get("/clean").status_code, 302)
        with self.client.session_transaction() as session:
            self.assertNotIn("robot_verified_at", session)
        for path in ("/", "/clean", "/api/profile", "/api/clean", "/api/wheel/prizes"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)
        result = self.client.post(
            "/api/clean", headers=self.headers,
            json={"action": "start", "job_id": "verify-job-00001", "selected": ["one"]},
        )
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json["ok"])
        self.assertEqual(result.json["job"]["id"], "verify-job-00001")
        with self.client.session_transaction() as session:
            self.assertNotIn("robot_verified_at", session)

    def test_legacy_verify_redirects_without_bypassing_csrf(self):
        response = self.client.get("/verify")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/")
        self.assertEqual(self.client.post("/verify").status_code, 403)
        response = self.client.post("/verify", headers=self.headers)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/")
        with self.client.session_transaction() as session:
            self.assertNotIn("robot_verified_at", session)
        self.assertEqual(self.client.get("/clean").status_code, 200)


if __name__ == "__main__":
    unittest.main()
