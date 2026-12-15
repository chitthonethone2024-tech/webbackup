"""Isolated behavioral tests for pvp.py using a snapshotting in-memory Mongo fake.

Run with: python3 scripts/test_pvp_engine.py
No application module or live MongoDB is imported or contacted.
"""
from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pvp


class _Result:
    def __init__(self, modified_count=0, inserted_id=None):
        self.modified_count = modified_count
        self.inserted_id = inserted_id


class _Session:
    """Single-process snapshot transaction; exceptions restore every collection."""

    def __init__(self, client):
        self.client = client

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def with_transaction(self, callback, **_concerns):
        before = copy.deepcopy(self.client.database._documents)
        try:
            result = callback(self)
        except Exception:
            self.client.database._documents = before
            raise
        return result


class _Client:
    def __init__(self, database):
        self.database = database

    def start_session(self):
        return _Session(self)


class _Database:
    def __init__(self):
        self._documents = {}

    def __getitem__(self, name):
        self._documents.setdefault(name, [])
        return _Collection(self, name)


class _Collection:
    def __init__(self, database, name):
        self.database = database
        self.name = name

    @property
    def _rows(self):
        return self.database._documents.setdefault(self.name, [])

    @staticmethod
    def _matches(document, query):
        for key, expected in query.items():
            if key == "$expr":
                if not _Collection._eval_expr(document, expected):
                    return False
                continue
            actual = document.get(key)
            if isinstance(expected, dict):
                for operator, operand in expected.items():
                    if operator == "$ne" and actual == operand:
                        return False
                    if operator == "$gte" and (actual is None or actual < operand):
                        return False
                    if operator == "$in" and actual not in operand:
                        return False
            elif actual != expected:
                return False
        return True

    @staticmethod
    def _eval_expr(document, expression):
        if "$and" in expression:
            return all(_Collection._eval_expr(document, part) for part in expression["$and"])
        if "$in" in expression:
            value, choices = expression["$in"]
            return _Collection._eval_expr(document, value) in choices
        if "$type" in expression:
            value = expression["$type"]
            if isinstance(value, str) and value.startswith("$"):
                value = document.get(value[1:])
            if isinstance(value, bool):
                return "bool"
            if isinstance(value, int):
                return "int"
            if isinstance(value, float):
                return "double"
            if value is None:
                return "null"
            return "string"
        if "$lte" in expression:
            left, right = expression["$lte"]
            left = _Collection._eval_expr(document, left) if isinstance(left, dict) else document.get(left[1:]) if isinstance(left, str) and left.startswith("$") else left
            right = _Collection._eval_expr(document, right) if isinstance(right, dict) else document.get(right[1:]) if isinstance(right, str) and right.startswith("$") else right
            return left is not None and left <= right
        return expression

    def find_one(self, query, projection=None, session=None):
        del session
        for row in self._rows:
            if self._matches(row, query):
                result = copy.deepcopy(row)
                if projection:
                    include = {key for key, value in projection.items() if value}
                    exclude_id = projection.get("_id") == 0
                    if include:
                        result = {key: result[key] for key in include if key in result}
                        if not exclude_id and "_id" in row:
                            result["_id"] = row["_id"]
                return result
        return None

    def insert_one(self, document, session=None):
        del session
        row = copy.deepcopy(document)
        if any(existing.get("_id") == row.get("_id") for existing in self._rows):
            raise ValueError("duplicate _id")
        self._rows.append(row)
        return _Result(inserted_id=row.get("_id"))

    def update_one(self, query, update, session=None):
        del session
        for row in self._rows:
            if self._matches(row, query):
                before = copy.deepcopy(row)
                for key, amount in update.get("$inc", {}).items():
                    row[key] = row.get(key, 0) + amount
                for key, value in update.get("$set", {}).items():
                    row[key] = copy.deepcopy(value)
                return _Result(modified_count=int(row != before))
        return _Result()

    def replace_one(self, query, replacement, session=None):
        del session
        for index, row in enumerate(self._rows):
            if self._matches(row, query):
                if row == replacement:
                    return _Result()
                self._rows[index] = copy.deepcopy(replacement)
                return _Result(modified_count=1)
        return _Result()


class _FakeMongoWebDB:
    def __init__(self, wallets):
        self.database = _Database()
        self._client = _Client(self.database)
        self._users = self.database["users"]
        self._users.database = self.database
        for uid, balance in wallets.items():
            self._users.insert_one({"_id": uid, "id": uid, "coins": balance})

    def rows(self, collection):
        return self.database._documents.get(collection, [])

    def snapshot(self):
        return copy.deepcopy(self.database._documents)

    def wallet(self, uid):
        row = self._users.find_one({"id": uid})
        return row["coins"]

    def current_round(self):
        return self.database[pvp.ROUND_COLLECTION].find_one({"_id": pvp.CURRENT_ID})


def _bet(db, uid, amount, request_id, round_id, seed="seed"):
    return pvp.bet(db, uid, f"Player {uid}", amount, request_id, round_id, seed)


class PvPEngineTests(unittest.TestCase):
    def setUp(self):
        self.db = _FakeMongoWebDB({101: 1_000, 202: 1_000})
        self.clock = patch.object(pvp.time, "time", return_value=1_000.0)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def initialize(self):
        result = pvp.tick(self.db, 101)
        self.assertTrue(result["ok"], result)
        return result

    def test_tick_initializes_the_singleton(self):
        result = self.initialize()
        current = self.db.current_round()
        self.assertTrue(result["created"])
        self.assertEqual(current["_id"], pvp.CURRENT_ID)
        self.assertEqual(current["phase"], "OPEN")
        self.assertEqual(current["escrow_cents"], 0)
        self.assertEqual(current["participant_count"], 0)
        self.assertEqual(pvp.tick(self.db, 101)["round_id"], current["round_id"])
        self.assertEqual(len(self.db.rows(pvp.ROUND_COLLECTION)), 1)

    def test_bet_conditionally_debits_wallet_and_updates_round_escrow(self):
        round_id = self.initialize()["round_id"]
        result = _bet(self.db, 101, 275, "req-1", round_id, "alice-seed")
        current = self.db.current_round()
        self.assertTrue(result["ok"] and result["accepted"], result)
        self.assertFalse(result["replayed"])
        self.assertEqual(self.db.wallet(101), 725)
        self.assertEqual(current["escrow_cents"], 275)
        self.assertEqual(current["participant_count"], 1)
        self.assertEqual(current["phase"], "WAITING")
        self.assertEqual(len(current["entries"]), 1)
        self.assertEqual(current["entries"][0]["amount_cents"], 275)
        self.assertEqual(len(self.db.rows(pvp.BET_COLLECTION)), 1)
        self.assertEqual(self.db.rows(pvp.BET_COLLECTION)[0]["status"], "ACCEPTED")

    def test_duplicate_request_replays_and_payload_mismatch_rejects(self):
        round_id = self.initialize()["round_id"]
        first = _bet(self.db, 101, 200, "same-request", round_id, "same-seed")
        before_mismatch = self.db.snapshot()
        replay = _bet(self.db, 101, 200, "same-request", round_id, "same-seed")
        self.assertTrue(replay["ok"] and replay["replayed"], replay)
        self.assertEqual(replay["request_key"], first["request_key"])
        self.assertEqual(self.db.snapshot(), before_mismatch)
        mismatch = _bet(self.db, 101, 201, "same-request", round_id, "same-seed")
        self.assertFalse(mismatch["ok"])
        self.assertIn("different payload", mismatch["error"])
        self.assertEqual(self.db.snapshot(), before_mismatch)

    def test_insufficient_funds_leaves_round_wallet_and_receipt_unchanged(self):
        round_id = self.initialize()["round_id"]
        before = self.db.snapshot()
        result = _bet(self.db, 101, 1_001, "too-large", round_id)
        self.assertFalse(result["ok"])
        self.assertIn("Insufficient", result["error"])
        self.assertEqual(self.db.snapshot(), before)
        self.assertEqual(self.db.wallet(101), 1_000)
        self.assertEqual(self.db.rows(pvp.BET_COLLECTION), [])

    def test_expired_single_player_round_is_fully_refunded(self):
        round_id = self.initialize()["round_id"]
        accepted = _bet(self.db, 101, 375, "solo", round_id, "solo-seed")
        self.assertTrue(accepted["ok"], accepted)
        self.assertEqual(self.db.wallet(101), 625)
        with patch.object(pvp.time, "time", return_value=1_000.0 + pvp.SINGLE_PLAYER_WAIT_SECONDS):
            advanced = pvp.tick(self.db, 101)
        self.assertTrue(advanced["ok"] and advanced["advanced"], advanced)
        self.assertEqual(advanced["settlement"]["status"], "REFUNDED")
        self.assertEqual(self.db.wallet(101), 1_000)
        archive = next(row for row in self.db.rows(pvp.ROUND_COLLECTION) if row.get("round_id") == round_id and row.get("_id") != pvp.CURRENT_ID)
        self.assertEqual(archive["pot_cents"], 375)
        self.assertEqual(archive["participants"][0]["payout_cents"], 375)
        self.assertEqual(archive["proof"]["refund_ref"], archive["proof"]["entries"][0]["player_ref"])
        receipt = self.db.rows(pvp.BET_COLLECTION)[0]
        self.assertEqual((receipt["status"], receipt["payout_cents"]), ("REFUNDED", 375))
        self.assertTrue(pvp.verify_proof(archive["proof"]))

    def test_two_player_settlement_pays_complete_pot_once(self):
        round_id = self.initialize()["round_id"]
        self.assertTrue(_bet(self.db, 101, 300, "p1", round_id)["ok"])
        self.assertTrue(_bet(self.db, 202, 450, "p2", round_id)["ok"])
        self.assertEqual(self.db.wallet(101), 700)
        self.assertEqual(self.db.wallet(202), 550)
        spin_started_at = 1_000.0 + pvp.MULTIPLAYER_WAIT_SECONDS
        with patch.object(pvp.time, "time", return_value=spin_started_at):
            spinning = pvp.tick(self.db, 101)
        self.assertTrue(spinning["ok"] and spinning["spin_started"], spinning)
        self.assertEqual(self.db.current_round()["phase"], "SPINNING")
        self.assertEqual(pvp.state(self.db, 101)["round"]["spin_ends_at"],
                         spin_started_at + pvp.SPIN_DURATION_SECONDS)
        self.assertEqual((self.db.wallet(101), self.db.wallet(202)), (700, 550))
        with patch.object(pvp.time, "time", return_value=spin_started_at + pvp.SPIN_DURATION_SECONDS - 0.1):
            still_spinning = pvp.tick(self.db, 101)
        self.assertNotIn("settlement", still_spinning)
        with patch.object(pvp.time, "time", return_value=spin_started_at + pvp.SPIN_DURATION_SECONDS):
            result = pvp.tick(self.db, 101)
        self.assertTrue(result["ok"] and result["advanced"], result)
        self.assertEqual(result["settlement"]["status"], "SETTLED")
        self.assertEqual(result["settlement"]["round_id"], round_id)
        self.assertEqual(sum(player["amount_cents"] for player in result["settlement"]["players"]), 750)
        stored_settlement = self.db.current_round()["last_settlement"]
        self.assertEqual(stored_settlement, {key: result["settlement"][key] for key in stored_settlement})
        archive = next(row for row in self.db.rows(pvp.ROUND_COLLECTION) if row.get("round_id") == round_id and row.get("_id") != pvp.CURRENT_ID)
        self.assertEqual(archive["pot_cents"], 750)
        payouts = {p["uid"]: p["payout_cents"] for p in archive["participants"]}
        self.assertEqual(sum(payouts.values()), 750)
        self.assertEqual(sum(payout > 0 for payout in payouts.values()), 1)
        winner_uid = next(uid for uid, payout in payouts.items() if payout)
        self.assertEqual(self.db.wallet(winner_uid), 1_000 + (750 - (300 if winner_uid == 101 else 450)))
        loser_uid = 202 if winner_uid == 101 else 101
        self.assertEqual(self.db.wallet(loser_uid), 1_000 - (450 if loser_uid == 202 else 300))
        receipts = self.db.rows(pvp.BET_COLLECTION)
        self.assertEqual(sum(receipt["payout_cents"] for receipt in receipts), 750)
        self.assertEqual(sum(receipt["status"] == "SETTLED" for receipt in receipts), 2)
        self.assertTrue(pvp.verify_proof(archive["proof"]))
        wallets_after_settlement = (self.db.wallet(101), self.db.wallet(202))
        with patch.object(pvp.time, "time", return_value=spin_started_at + pvp.SPIN_DURATION_SECONDS + 1):
            second_tick = pvp.tick(self.db, 101)
        self.assertTrue(second_tick["ok"])
        self.assertEqual(second_tick["settlement"]["round_id"], round_id)
        self.assertEqual((self.db.wallet(101), self.db.wallet(202)), wallets_after_settlement)
        with patch.object(pvp.time, "time", return_value=spin_started_at + pvp.SPIN_DURATION_SECONDS + 46):
            expired_event = pvp.tick(self.db, 101)
        self.assertNotIn("settlement", expired_event)
        self.assertEqual(len([row for row in self.db.rows(pvp.ROUND_COLLECTION) if row.get("status") == "SETTLED"]), 1)

    def test_expired_legacy_open_round_with_two_players_starts_spin(self):
        round_id = self.initialize()["round_id"]
        self.assertTrue(_bet(self.db, 101, 300, "legacy-open-p1", round_id)["ok"])
        self.assertTrue(_bet(self.db, 202, 450, "legacy-open-p2", round_id)["ok"])
        legacy = self.db.current_round()
        legacy.update(phase="OPEN", version=int(legacy["version"]) + 1)
        self.db.database[pvp.ROUND_COLLECTION].replace_one({"_id": pvp.CURRENT_ID}, legacy)
        spin_started_at = 1_000.0 + pvp.MULTIPLAYER_WAIT_SECONDS
        with patch.object(pvp.time, "time", return_value=spin_started_at):
            result = pvp.tick(self.db, 101)
        self.assertTrue(result["ok"] and result["spin_started"], result)
        self.assertEqual(self.db.current_round()["phase"], "SPINNING")
        self.assertNotIn("settlement", result)
        self.assertEqual((self.db.wallet(101), self.db.wallet(202)), (700, 550))

    def test_verify_proof_detects_transcript_tampering(self):
        round_id = self.initialize()["round_id"]
        self.assertTrue(_bet(self.db, 101, 25, "proof-1", round_id)["ok"])
        self.assertTrue(_bet(self.db, 202, 40, "proof-2", round_id)["ok"])
        spin_started_at = 1_000.0 + pvp.MULTIPLAYER_WAIT_SECONDS
        with patch.object(pvp.time, "time", return_value=spin_started_at):
            self.assertTrue(pvp.tick(self.db, 101)["spin_started"])
        with patch.object(pvp.time, "time", return_value=spin_started_at + pvp.SPIN_DURATION_SECONDS):
            result = pvp.tick(self.db, 101)
        self.assertTrue(result["ok"], result)
        proof = copy.deepcopy(result["settlement"]["proof"])
        self.assertTrue(pvp.verify_proof(proof))
        proof["entries"][0]["amount_cents"] += 1
        self.assertFalse(pvp.verify_proof(proof))

    def test_repeated_player_win_is_assigned_to_the_selected_bet_receipt(self):
        self.db = _FakeMongoWebDB({101: 2_000, 202: 2_000})
        round_id = self.initialize()["round_id"]
        self.assertTrue(_bet(self.db, 101, 1, "first-entry", round_id, "first-seed")["ok"])
        current = self.db.current_round()
        second_seed = None
        for index in range(1_000):
            candidate_seed = f"second-seed-{index}"
            prospective = current["entries"] + [
                {"uid": 101, "name": "Player 101", "amount_cents": 1_000,
                 "client_seed": candidate_seed, "nonce": 1},
                {"uid": 202, "name": "Player 202", "amount_cents": 1_000,
                 "client_seed": "opponent-seed", "nonce": 2},
            ]
            draw = pvp._draw(current["secret_hex"], round_id, prospective)
            if draw["winner_uid"] == 101 and draw["winning_nonce"] == 1:
                second_seed = candidate_seed
                break
        self.assertIsNotNone(second_seed, "could not construct deterministic later-entry win")
        self.assertTrue(_bet(self.db, 101, 1_000, "second-entry", round_id, second_seed)["ok"])
        self.assertTrue(_bet(self.db, 202, 1_000, "opponent-entry", round_id, "opponent-seed")["ok"])

        spin_started_at = 1_000.0 + pvp.MULTIPLAYER_WAIT_SECONDS
        with patch.object(pvp.time, "time", return_value=spin_started_at):
            self.assertTrue(pvp.tick(self.db, 101)["spin_started"])
        with patch.object(pvp.time, "time", return_value=spin_started_at + pvp.SPIN_DURATION_SECONDS):
            settled = pvp.tick(self.db, 101)
        self.assertTrue(settled["ok"] and settled["advanced"], settled)
        archive = next(row for row in self.db.rows(pvp.ROUND_COLLECTION)
                       if row.get("round_id") == round_id and row.get("_id") != pvp.CURRENT_ID)
        receipts = {row["request_id"]: row for row in self.db.rows(pvp.BET_COLLECTION)}
        self.assertEqual(archive["winner_id"], 101)
        self.assertEqual(archive["proof"]["winner_nonce"], 1)
        self.assertEqual(receipts["first-entry"]["payout_cents"], 0)
        self.assertEqual(receipts["second-entry"]["payout_cents"], 2_001)
        self.assertEqual(receipts["opponent-entry"]["payout_cents"], 0)
        self.assertTrue(pvp.verify_proof(archive["proof"]))
        proof = copy.deepcopy(archive["proof"])
        proof["winner_nonce"] = 0
        self.assertFalse(pvp.verify_proof(proof))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PvPEngineTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
