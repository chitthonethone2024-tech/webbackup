from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import sys
from copy import deepcopy
from threading import Lock
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import db as db_module


class FakeMongoCollection:
    """Small atomic document-store fake for exercising Mongo CAS logic."""
    def __init__(self):
        self.documents = {}
        self.lock = Lock()

    def find_one(self, query):
        with self.lock:
            return deepcopy(self.documents.get(query.get("_id")))

    def find(self, query):
        prefix = query.get("_id", {}).get("$regex", "")
        with self.lock:
            return [deepcopy(value) for key, value in self.documents.items()
                    if key.startswith(prefix)]

    def replace_one(self, query, replacement):
        with self.lock:
            current = self.documents.get(query.get("_id"))
            expected = query.get("version")
            if current is None:
                return SimpleNamespace(matched_count=0)
            if isinstance(expected, dict):
                matches = ("version" not in current) if expected.get("$exists") is False else ("version" in current)
            else:
                matches = current.get("version") == expected
            if not matches:
                return SimpleNamespace(matched_count=0)
            self.documents[replacement["_id"]] = deepcopy(replacement)
            return SimpleNamespace(matched_count=1)

    def insert_one(self, document):
        from pymongo.errors import DuplicateKeyError
        with self.lock:
            if document["_id"] in self.documents:
                raise DuplicateKeyError("duplicate _id")
            self.documents[document["_id"]] = deepcopy(document)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        old_dir = db_module.LocalWebDB._DIR
        root = Path(tmp)

        def new_store(name):
            path = root / name
            path.mkdir()
            db_module.LocalWebDB._DIR = path
            store = db_module.LocalWebDB()
            store._DIR = path
            return store

        try:
            store = new_store("fifo")

            # Five regular users enter; later arrivals receive durable FIFO tickets.
            for uid in range(101, 106):
                assert store.admission_status(f"p-{uid}", uid, 5, 45)["admitted"]
            sixth = store.admission_status("p-106", 106, 5, 45)
            seventh = store.admission_status("p-107", 107, 5, 45)
            assert not sixth["admitted"] and sixth["position"] == 1
            assert not seventh["admitted"] and seventh["position"] == 2

            # A release immediately hands the seat to the oldest waiter.
            store.release_admission_presence("p-103", 5)
            assert store.admission_status("p-106", 106, 5, 45)["admitted"]
            seventh = store.admission_status("p-107", 107, 5, 45)
            assert not seventh["admitted"] and seventh["position"] == 1

            # A second session for the same Telegram identity does not take another seat.
            dedupe = new_store("dedupe")
            assert dedupe.admission_status("first-device", 900, 1, 45)["admitted"]
            assert dedupe.admission_status("second-device", 900, 1, 45)["admitted"]
            dedupe.release_admission_presence("first-device", 1)
            assert dedupe.admission_status("second-device", 900, 1, 45)["admitted"]
            assert sum(1 for key, row in dedupe._load("web_presence").items()
                       if key.startswith("admission-user-") and row.get("status") == "active") == 1

            # Concurrent admission calls still produce exactly the configured cap.
            concurrent = new_store("concurrent")
            with ThreadPoolExecutor(max_workers=12) as pool:
                list(pool.map(lambda uid: concurrent.admission_status(f"c-{uid}", uid, 5, 45), range(1000, 1020)))
            active = [row for key, row in concurrent._load("web_presence").items()
                      if key.startswith("admission-user-") and row.get("status") == "active"]
            assert len(active) == 5, len(active)

            # Mongo's single-document CAS path preserves the cap under concurrent callers.
            mongo = object.__new__(db_module.MongoWebDB)
            mongo._presence = FakeMongoCollection()
            with ThreadPoolExecutor(max_workers=16) as pool:
                list(pool.map(lambda uid: mongo.admission_status(f"m-{uid}", uid, 5, 45), range(3000, 3025)))
            mongo_state = mongo._presence.find_one({"_id": "admission-state"})
            mongo_active = [row for row in mongo_state["users"].values() if row.get("status") == "active"]
            mongo_waiting = [row for row in mongo_state["users"].values() if row.get("status") == "waiting"]
            assert len(mongo_active) == 5, len(mongo_active)
            assert len(mongo_waiting) == 20, len(mongo_waiting)
            first_waiter = min(mongo_waiting, key=lambda row: (row["joined_at"], row["user_id"]))
            departing = mongo_active[0]
            mongo.release_admission_presence(departing["presence_id"], 5, departing["user_id"])
            mongo_state = mongo._presence.find_one({"_id": "admission-state"})
            assert sum(row.get("status") == "active" for row in mongo_state["users"].values()) == 5
            assert mongo_state["users"][str(first_waiter["user_id"])]["status"] == "active"

            # A stale active lease expires while a live waiter renews and is promoted.
            mongo_expiry = object.__new__(db_module.MongoWebDB)
            mongo_expiry._presence = FakeMongoCollection()
            clock = [5000.0]
            with patch.object(db_module.time, "time", side_effect=lambda: clock[0]):
                assert mongo_expiry.admission_status("mongo-active", 4000, 1, 45)["admitted"]
                assert not mongo_expiry.admission_status("mongo-waiter", 4001, 1, 45)["admitted"]
                clock[0] += 30
                assert not mongo_expiry.admission_status("mongo-waiter", 4001, 1, 45)["admitted"]
                clock[0] += 16
                assert mongo_expiry.admission_status("mongo-waiter", 4001, 1, 45)["admitted"]

            # Expired seats and tickets are pruned; a fresh visitor can enter.
            expiring = new_store("expiry")
            clock = [1000.0]
            with patch.object(db_module.time, "time", side_effect=lambda: clock[0]):
                assert expiring.admission_status("short", 2000, 1, 10)["admitted"]
                assert not expiring.admission_status("queued", 2001, 1, 10)["admitted"]
                clock[0] += 11
                assert expiring.admission_status("fresh", 2002, 1, 10)["admitted"]
        finally:
            db_module.LocalWebDB._DIR = old_dir
    print("FIFO admission capacity tests: OK")


if __name__ == "__main__":
    main()
