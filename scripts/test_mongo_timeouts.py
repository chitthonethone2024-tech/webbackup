"""Regression tests for MongoDB read timeout configuration."""
import os
import unittest
from unittest.mock import patch

import config_store
import db


class MongoTimeoutTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
