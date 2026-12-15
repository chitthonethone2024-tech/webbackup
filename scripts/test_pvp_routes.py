"""Synthetic-only HTTP integration tests for Guess PvP routes."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app as web
import config_store
import db
import pvp


class PvPRouteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="pvp-route-test-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for target, value in (
            ("config_store._CONFIG_FILE", root / "config.json"),
            ("config_store._cache", None),
            ("db.LocalWebDB._DIR", root),
            ("app.is_configured", lambda: True),
            ("app._owner_id", lambda: 42),
        ):
            active = patch(target, value)
            active.start()
            self.addCleanup(active.stop)
        environment = patch.dict("os.environ", {
            "MONGO_URI": "", "VERCEL": "0", "MAINTENANCE_MODE": "0",
            "SITE_TITLE": "", "SITE_SUBTITLE": "", "ADSGRAM_BLOCK_ID": "",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.store = db.LocalWebDB()
        self.store.ensure_user(42, "Test Player", "test_player")
        self.store.add_coins(42, 12_345)
        get_db_patch = patch("app.get_db", return_value=self.store)
        get_db_patch.start()
        self.addCleanup(get_db_patch.stop)
        self.client = web.app.test_client()
        self.csrf = "synthetic-pvp-csrf-token"
        self.headers = {"X-CSRF-Token": self.csrf}
        with self.client.session_transaction() as session:
            session.update(user_id=42, first_name="Test Player", username="test_player",
                           csrf_token=self.csrf)

    def test_page_and_home_entry_register_pvp(self):
        page = self.client.get("/pvp")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Guess PvP", page.data)
        self.assertIn(b"SHARED BOT WALLET", page.data)
        self.assertIn(b"pvpWheelFace", page.data)
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn(b"Guess PvP", home.data)
        self.assertIn(b"/pvp", home.data)

    def test_state_maps_round_cent_values_and_never_exposes_player_ids(self):
        fake_round = {
            "round_id": "ab12cd", "phase": "COUNTDOWN", "commitment": "c" * 64,
            "cutoff_at": 1234.0, "pot_cents": 1_500, "my_stake_cents": 500,
            "algorithm": pvp.ALGORITHM, "entries": [
                {"name": "Test Player", "stake_cents": 500},
                {"name": "Other Player", "stake_cents": 1_000},
            ],
        }
        with patch.object(web.pvp_game, "state", return_value={"ok": True, "round": fake_round}), \
             patch.object(web.pvp_game, "history", return_value={"ok": True, "history": [{"winner_name": "Other Player"}]}), \
             patch.object(web.pvp_game, "leaders", return_value={"ok": True, "leaders": [{"name": "Other Player", "wins": 2, "payout_cents": 2_000}]}):
            response = self.client.get("/api/pvp/state?include_meta=1")
        self.assertEqual(response.status_code, 200, response.json)
        body = response.json
        self.assertEqual(body["balance"], 12_345)
        self.assertEqual(body["round"]["id"], "ab12cd")
        self.assertEqual(body["round"]["ends_at"], 1234.0)
        self.assertEqual(body["round"]["pot"], 1_500)
        self.assertEqual(body["round"]["my_chance"], 100.0 / 3)
        self.assertEqual(body["round"]["players"][0]["chance"], 100.0 / 3)
        self.assertEqual(body["leaders"][0]["winnings_cents"], 2_000)
        self.assertNotIn("user_id", body["round"]["players"][0])

    def test_live_state_skips_history_and_leaderboard_queries(self):
        with patch.object(web.pvp_game, "state", return_value={"ok": True, "round": None}), \
             patch.object(web.pvp_game, "history") as history, \
             patch.object(web.pvp_game, "leaders") as leaders:
            response = self.client.get("/api/pvp/state")
        self.assertEqual(response.status_code, 200, response.json)
        self.assertNotIn("history", response.json)
        self.assertNotIn("leaders", response.json)
        history.assert_not_called()
        leaders.assert_not_called()

    def test_tick_requires_login_and_csrf_then_calls_request_driven_recovery(self):
        with patch.object(web.pvp_game, "tick", return_value={"ok": True, "created": True, "advanced": False, "spin_started": True}) as tick:
            with self.client.session_transaction() as session:
                session.clear()
            guest = self.client.get("/api/pvp/state")
            self.assertEqual(guest.status_code, 401)
            with self.client.session_transaction() as session:
                session.update(user_id=42, csrf_token=self.csrf)
            denied = self.client.post("/api/pvp/tick", json={})
            self.assertEqual(denied.status_code, 403)
            accepted = self.client.post("/api/pvp/tick", json={}, headers=self.headers)
        self.assertEqual(accepted.status_code, 200, accepted.json)
        self.assertTrue(accepted.json["spin_started"])
        tick.assert_called_once_with(self.store, 42)

    def test_tick_returns_only_safe_server_settlement_fields(self):
        outcome = {
            "round_id": "ab12cd", "status": "SETTLED", "pot_cents": 750,
            "winner_name": "Test Player", "winner_ref": "a" * 24,
            "settled_at": 1_234.5,
            "players": [{"player_ref": "a" * 24, "amount_cents": 300},
                        {"player_ref": "b" * 24, "amount_cents": 450},
                        {"player_ref": "invalid", "amount_cents": 5}],
            "winner_id": 42, "proof": {"secret": "must not reach the browser"},
        }
        with patch.object(web.pvp_game, "tick", return_value={
            "ok": True, "created": False, "advanced": True, "settlement": outcome,
        }):
            response = self.client.post("/api/pvp/tick", json={}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        summary = response.json["settlement"]
        self.assertEqual(summary["winner_ref"], "a" * 24)
        self.assertEqual(len(summary["players"]), 2)
        self.assertNotIn("winner_id", summary)
        self.assertNotIn("proof", summary)

    def test_join_uses_session_identity_exact_cents_and_idempotent_payload_fields(self):
        result = {"ok": True, "accepted": True, "replayed": False,
                  "receipt": {"amount_cents": 125}, "request_key": "r.sig"}
        with patch.object(web.pvp_game, "bet", return_value=result) as bet:
            response = self.client.post("/api/pvp/join", json={
                "amount": 1.25, "request_id": "request_1", "round_id": "ab12cd",
                "client_seed": "random-seed", "user_id": 999,
            }, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["balance"], 12_345)
        bet.assert_called_once_with(self.store, 42, "Test Player", 125,
                                    "request_1", "ab12cd", "random-seed")

    def test_join_rejects_bad_precision_and_missing_csrf_before_debit(self):
        with patch.object(web.pvp_game, "bet") as bet:
            too_precise = self.client.post("/api/pvp/join", json={
                "amount": 0.105, "request_id": "request_2", "round_id": "ab12cd",
                "client_seed": "seed",
            }, headers=self.headers)
            extreme = self.client.post("/api/pvp/join", json={
                "amount": "1e999999", "request_id": "request_4", "round_id": "ab12cd",
                "client_seed": "seed",
            }, headers=self.headers)
            no_csrf = self.client.post("/api/pvp/join", json={
                "amount": 1, "request_id": "request_3", "round_id": "ab12cd",
                "client_seed": "seed",
            })
        self.assertEqual(too_precise.status_code, 400)
        self.assertEqual(extreme.status_code, 400)
        self.assertEqual(no_csrf.status_code, 403)
        bet.assert_not_called()

    def test_transaction_unavailability_fails_closed_without_local_json_debit(self):
        before = self.store.get_balance(42)
        response = self.client.post("/api/pvp/tick", json={}, headers=self.headers)
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json["ok"])
        self.assertEqual(self.store.get_balance(42), before)


if __name__ == "__main__":
    unittest.main()
