"""Synthetic-only regressions for atomic Rocket wallet debits."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import app as web
import config_store
import db


class _Session:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def with_transaction(self, callback):
        return callback(self)


class RocketBetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="rocket-bet-test-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for target, value in (
            ("config_store._CONFIG_FILE", root / "config.json"),
            ("config_store._cache", None), ("db.LocalWebDB._DIR", root),
            ("db._db", None), ("app.is_configured", lambda: True),
            ("app._owner_id", lambda: 42),
        ):
            active = patch(target, value)
            active.start()
            self.addCleanup(active.stop)
        environment = patch.dict("os.environ", {
            "SITE_TITLE": "", "SITE_SUBTITLE": "", "MONGO_URI": "",
            "MAINTENANCE_MODE": "0",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.client = web.app.test_client()
        self.headers = {"X-CSRF-Token": "synthetic-rocket-csrf"}
        with self.client.session_transaction() as session:
            session.update(user_id=42, first_name="Player", csrf_token=self.headers["X-CSRF-Token"])
        self.store = db.get_db()
        self.store.set_rocket_show(True)
        self.store.ensure_user(42, "Player", "")
        users = self.store._load("users")
        users["42"]["coins"] = 1000
        self.store._u("users", users)
        self.store.reset_web_pool("rocket")
        self.store.add_rocket_pool(500)
        self.store.set_rocket_state({
            "round_id": "bet-test-round", "phase": "BETTING_OPEN",
            "ends_at": time.time() + 60, "bets": {}, "history": [],
        })

    def clear_bet_cooldown(self):
        entry = self.store._load("web_controls").get("action:42:api_rocket_bet")
        if entry:
            self.store.finish_action(42, "api_rocket_bet", entry["token"])

    def set_balance(self, amount):
        users = self.store._load("users")
        users["42"]["coins"] = amount
        self.store._u("users", users)

    def test_route_rejects_insufficient_wallet_and_prevents_duplicate_debit(self):
        self.set_balance(50)
        before_pool = self.store.get_rocket_pool()
        poor = self.client.post(
            "/api/rocket/bet", json={"amount": 1, "round_id": "bet-test-round"},
            headers=self.headers,
        )
        self.assertEqual(poor.status_code, 400)
        self.assertEqual(poor.json["error"], "Insufficient balance")
        self.assertEqual(self.store.get_balance(42), 50)
        self.assertEqual(self.store.get_rocket_pool(), before_pool)
        self.assertEqual(self.store.get_rocket_state()["bets"], {})

        self.clear_bet_cooldown()
        self.set_balance(1000)
        placed = self.client.post(
            "/api/rocket/bet", json={"amount": 1, "round_id": "bet-test-round"},
            headers=self.headers,
        )
        self.assertEqual(placed.status_code, 200, placed.json)
        self.assertEqual(self.store.get_balance(42), 900)
        self.assertEqual(self.store.get_rocket_pool(), before_pool + 100)
        self.clear_bet_cooldown()
        duplicate = self.client.post(
            "/api/rocket/bet", json={"amount": 1, "round_id": "bet-test-round"},
            headers=self.headers,
        )
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.json["error"], "You already placed a bet")
        self.assertEqual(self.store.get_balance(42), 900)
        self.assertEqual(self.store.get_rocket_pool(), before_pool + 100)

    def test_local_concurrent_duplicate_bets_commit_once(self):
        self.set_balance(100)
        self.store.set_rocket_state({
            "round_id": "concurrent-round", "phase": "BETTING_OPEN",
            "ends_at": time.time() + 60, "bets": {},
        })
        with ThreadPoolExecutor(max_workers=12) as executor:
            results = list(executor.map(
                lambda _index: self.store.place_rocket_bet(42, 60, "concurrent-round"),
                range(12),
            ))
        self.assertEqual(sum(result["ok"] for result in results), 1)
        self.assertEqual(self.store.get_balance(42), 40)
        self.assertEqual(self.store.get_rocket_pool(), 560)
        self.assertEqual(self.store.get_rocket_state()["bets"]["42"]["amount"], 60)

    def test_local_failed_commit_restores_wallet_pool_round_and_disk(self):
        original_save = self.store._save
        failed = False

        def fail_once(name):
            nonlocal failed
            if name == "rocket_round" and not failed:
                failed = True
                raise OSError("synthetic disk failure")
            return original_save(name)

        with patch.object(self.store, "_save", side_effect=fail_once):
            with self.assertRaisesRegex(OSError, "synthetic disk failure"):
                self.store.place_rocket_bet(42, 100, "bet-test-round")
        self.assertEqual(self.store.get_balance(42), 1000)
        self.assertEqual(self.store.get_rocket_pool(), 500)
        self.assertEqual(self.store.get_rocket_state()["bets"], {})
        reloaded = db.LocalWebDB()
        self.assertEqual(reloaded.get_balance(42), 1000)
        self.assertEqual(reloaded.get_rocket_pool(), 500)
        self.assertEqual(reloaded.get_rocket_state()["bets"], {})

    def test_route_fails_closed_when_transaction_method_raises(self):
        before = (self.store.get_balance(42), self.store.get_rocket_pool(),
                  self.store.get_rocket_state())
        with patch.object(self.store, "place_rocket_bet", side_effect=RuntimeError("no transaction")):
            response = self.client.post(
                "/api/rocket/bet", json={"amount": 1, "round_id": "bet-test-round"},
                headers=self.headers,
            )
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json["ok"])
        self.assertEqual((self.store.get_balance(42), self.store.get_rocket_pool(),
                          self.store.get_rocket_state()), before)

    def test_mongo_debit_is_conditional_and_duplicate_does_not_touch_wallet(self):
        mongo = object.__new__(db.MongoWebDB)
        mongo._client = Mock()
        session = _Session()
        mongo._client.start_session.return_value = session
        mongo._rocket = Mock()
        mongo._users = Mock()
        mongo._rocket.find_one.return_value = {
            "_id": "round", "round_id": "mongo-round", "phase": "BETTING_OPEN", "bets": {},
        }
        mongo._users.update_one.return_value = Mock(modified_count=0)
        mongo._rocket.find_one.return_value["round_id"] = "newer-round"
        stale = mongo.place_rocket_bet(42, 125, "mongo-round")
        self.assertEqual(stale["status"], 409)
        mongo._users.update_one.assert_not_called()
        mongo._rocket.find_one.return_value.update(round_id="mongo-round", phase="RUNNING")
        closed = mongo.place_rocket_bet(42, 125, "mongo-round")
        self.assertEqual(closed["error"], "Betting is closed")
        mongo._users.update_one.assert_not_called()
        mongo._rocket.find_one.return_value["phase"] = "BETTING_OPEN"
        poor = mongo.place_rocket_bet(42, 125, "mongo-round")
        self.assertEqual(poor["status"], 400)
        query, update = mongo._users.update_one.call_args.args[:2]
        self.assertEqual(query, {"id": 42, "coins": {"$gte": 125}})
        self.assertEqual(update, {"$inc": {"coins": -125}})
        self.assertIs(mongo._users.update_one.call_args.kwargs["session"], session)
        mongo._rocket.update_one.assert_not_called()

        mongo._users.reset_mock()
        mongo._users.update_one.return_value = Mock(modified_count=1)
        mongo._rocket.reset_mock()
        mongo._rocket.find_one.return_value["bets"] = {}
        committed = mongo.place_rocket_bet(42, 125, "mongo-round")
        self.assertTrue(committed["ok"])
        self.assertEqual(mongo._rocket.update_one.call_count, 2)
        reserve_call, pool_call = mongo._rocket.update_one.call_args_list
        self.assertIs(reserve_call.kwargs["session"], session)
        self.assertIs(pool_call.kwargs["session"], session)
        self.assertEqual(pool_call.args[0], {"_id": "pool"})
        self.assertEqual(pool_call.args[1], {"$inc": {"coins": 125}})
        self.assertTrue(pool_call.kwargs["upsert"])

        mongo._users.reset_mock()
        mongo._rocket.reset_mock()
        mongo._rocket.find_one.return_value["bets"] = {"42": {"amount": 10, "status": "ACTIVE"}}
        duplicate = mongo.place_rocket_bet(42, 125, "mongo-round")
        self.assertEqual(duplicate["status"], 409)
        mongo._users.update_one.assert_not_called()
        mongo._rocket.update_one.assert_not_called()

    def test_mongo_transaction_unavailability_is_not_fallback_debited(self):
        mongo = object.__new__(db.MongoWebDB)
        mongo._client = Mock()
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.with_transaction.side_effect = RuntimeError("transactions unsupported")
        mongo._client.start_session.return_value = session
        mongo._rocket = Mock()
        mongo._users = Mock()
        with self.assertRaisesRegex(RuntimeError, "transactions unsupported"):
            mongo.place_rocket_bet(42, 100, "mongo-round")
        mongo._users.update_one.assert_not_called()
        mongo._rocket.update_one.assert_not_called()


if __name__ == "__main__":
    unittest.main()
