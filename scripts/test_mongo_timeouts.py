"""Regression tests for MongoDB read timeout configuration."""
import os
import unittest
from unittest.mock import Mock, patch

import config_store
import db
import app as web
from flask import Flask
from pymongo.errors import NetworkTimeout


class MongoTimeoutTests(unittest.TestCase):
    def setUp(self):
        config_store.reload()

    def tearDown(self):
        config_store.reload()

    def test_web_database_client_allows_slow_cursor_reads(self):
        with patch("pymongo.MongoClient") as mongo_client:
            db.MongoWebDB("mongodb://synthetic.invalid", "test_db")
        self.assertEqual(mongo_client.call_args.kwargs["socketTimeoutMS"], 30000)

    def test_shared_config_client_allows_slow_reads(self):
        with patch.dict(os.environ, {"MONGO_URI": "mongodb://synthetic.invalid"}), \
             patch.object(config_store, "_mongo_client", None), \
             patch.object(config_store, "MongoClient") as mongo_client:
            config_store._collection()
        self.assertEqual(mongo_client.call_args.kwargs["socketTimeoutMS"], 30000)

    def test_shared_runtime_config_is_cached_across_requests(self):
        collection = Mock()
        collection.find_one.return_value = {"values": {"EVENT_CONFIG": "cached-event"}}
        app = Flask("config-cache-test")
        with patch.dict(os.environ, {
            "VERCEL": "", "MONGO_URI": "mongodb://synthetic.invalid", "EVENT_CONFIG": "",
        }), patch.object(config_store, "_collection", return_value=collection), \
             patch.object(config_store, "_local_load", return_value={}):
            for _ in range(2):
                with app.test_request_context("/"):
                    self.assertEqual(config_store.get("EVENT_CONFIG"), "cached-event")
        self.assertEqual(collection.find_one.call_count, 1)

    def test_saved_event_config_wins_over_environment_default(self):
        values = {}
        collection = Mock()
        collection.find_one.side_effect = lambda _query: {"values": dict(values)} if values else None

        def update_one(_query, update, upsert=False):
            assert upsert
            for path, value in update.get("$set", {}).items():
                values[path.removeprefix("values.")] = value

        collection.update_one.side_effect = update_one
        with patch.dict(os.environ, {
            "VERCEL": "", "MONGO_URI": "mongodb://synthetic.invalid",
            "EVENT_CONFIG": '{"enabled":false,"title":"Old env event"}',
        }), patch.object(config_store, "_collection", return_value=collection), \
             patch.object(config_store, "_local_load", return_value={}), \
             patch.object(web, "_cfg", config_store.get):
            config_store.save({"EVENT_CONFIG": '{"enabled":true,"title":"Saved event"}'})
            with web.app.test_request_context("/"):
                self.assertEqual(web._event_config()["title"], "Saved event")
            self.assertEqual(values["EVENT_CONFIG"], '{"enabled":true,"title":"Saved event"}')
        self.assertEqual(collection.find_one.call_count, 1)

    def test_expired_cache_serves_last_known_config_if_mongo_times_out(self):
        collection = Mock()
        collection.find_one.side_effect = [
            {"values": {"EVENT_CONFIG": "last-known-event"}},
            NetworkTimeout("simulated MongoDB timeout"),
        ]
        app = Flask("config-stale-test")
        with patch.dict(os.environ, {
            "VERCEL": "", "MONGO_URI": "mongodb://synthetic.invalid", "EVENT_CONFIG": "",
        }), patch.object(config_store, "_collection", return_value=collection), \
             patch.object(config_store, "_local_load", return_value={}), \
             patch.object(config_store, "_REMOTE_CACHE_TTL_SECONDS", 0):
            with app.test_request_context("/"):
                self.assertEqual(config_store.get("EVENT_CONFIG"), "last-known-event")
            with app.test_request_context("/"):
                self.assertEqual(config_store.get("EVENT_CONFIG"), "last-known-event")
        self.assertEqual(collection.find_one.call_count, 2)

    def test_cold_mongo_timeout_uses_local_config_and_suppresses_retries(self):
        collection = Mock()
        collection.find_one.side_effect = NetworkTimeout("simulated MongoDB timeout")
        app = Flask("config-offline-test")
        with patch.dict(os.environ, {
            "VERCEL": "", "MONGO_URI": "mongodb://synthetic.invalid", "SITE_TITLE": "",
        }), patch.object(config_store, "_collection", return_value=collection), \
             patch.object(config_store, "_local_load", return_value={"SITE_TITLE": "Saved locally"}):
            for _ in range(2):
                with app.test_request_context("/"):
                    self.assertEqual(config_store.get("SITE_TITLE"), "Saved locally")
        self.assertEqual(collection.find_one.call_count, 1)

    def test_homepage_survives_cold_config_timeout(self):
        collection = Mock()
        collection.find_one.side_effect = NetworkTimeout("simulated MongoDB timeout")
        display_db = Mock()
        display_db._display_cache = None
        display_db.get_public_media.return_value = {"logo": None, "ad": None, "slides": []}
        for method in ("get_rocket_show", "get_card_update_show", "get_wheel_show", "get_clean_show"):
            getattr(display_db, method).return_value = False
        with patch.dict(os.environ, {
            "VERCEL": "", "MONGO_URI": "mongodb://synthetic.invalid", "SITE_TITLE": "",
            "SITE_SUBTITLE": "", "BOT_USERNAME": "", "MAINTENANCE_MODE": "0",
        }), patch.object(config_store, "_collection", return_value=collection), \
             patch.object(config_store, "_local_load", return_value={}), \
             patch.object(web, "get_db", return_value=display_db):
            response = web.app.test_client().get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(collection.find_one.call_count, 1)


if __name__ == "__main__":
    unittest.main()
