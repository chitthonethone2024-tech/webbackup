"""Regression tests for removed web features and preserved account data.

Run after the application/template changes are complete:
    python -m unittest scripts.test_removed_features

The tests use only a temporary LocalWebDB and synthetic Telegram credentials.
A missing endpoint may return either 404 Not Found or 410 Gone; redirects,
authorization failures and successful responses are not treated as removal.
"""
from copy import deepcopy
import hashlib
import hmac
from html.parser import HTMLParser
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
import auth
import config_store
import db


BOT_TOKEN = "synthetic-removed-features-test-token"
OWNER_ID = 42
OTHER_ID = 43
REMOVED_PAGES = ("/market", "/auction", "/harem", "/wallet")
GONE_STATUSES = (404, 410)


def mini_data(user=None, age=0):
    """Produce Telegram WebApp initData signed with a synthetic bot token."""
    user = user if user is not None else {
        "id": OWNER_ID, "first_name": "Collector Nova", "username": "collector_nova"
    }
    fields = {"auth_date": str(int(time.time()) - age), "user": json.dumps(user)}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def widget_data(age=0):
    fields = {"id": str(OTHER_ID), "first_name": "Widget User",
              "username": "widget_user", "auth_date": str(int(time.time()) - age)}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    key = hashlib.sha256(BOT_TOKEN.encode()).digest()
    fields["hash"] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return fields


class HomeMarkup(HTMLParser):
    """Extract navigable links and readable text, excluding script/style code."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.labels = []
        self.ids = set()
        self.classes = set()
        self.text = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"script", "style"}:
            self._skip += 1
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if attrs.get("aria-label"):
            self.labels.append(attrs["aria-label"])
        if attrs.get("id"):
            self.ids.add(attrs["id"])
        self.classes.update(attrs.get("class", "").split())

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.text.append(data)


class RemovedFeaturesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for target, value in (
            ("config_store._CONFIG_FILE", self.root / "config.json"),
            ("config_store._cache", None),
            ("db.LocalWebDB._DIR", self.root),
            ("app.is_configured", lambda: True),
            ("app._owner_id", lambda: OWNER_ID),
            ("app._bot_token", lambda: BOT_TOKEN),
            ("app._bot_username", lambda: "synthetic_collector_bot"),
            ("auth._BOT_TOKEN_HASH", hashlib.sha256(BOT_TOKEN.encode()).digest()),
        ):
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        env = patch.dict("os.environ", {
            "MONGO_URI": "", "VERCEL": "0", "MAINTENANCE_MODE": "0",
            "SITE_TITLE": "", "SITE_SUBTITLE": "", "ADSGRAM_BLOCK_ID": "",
        })
        env.start()
        self.addCleanup(env.stop)
        testing = patch.dict(web.app.config, {"TESTING": True})
        testing.start()
        self.addCleanup(testing.stop)

        # Explicitly install the temporary store instead of allowing a MongoDB
        # configuration or a previous test's cached singleton to be reused.
        self.store = db.LocalWebDB()
        store_patch = patch("db._db", self.store)
        store_patch.start()
        self.addCleanup(store_patch.stop)
        self.store.ensure_user(OWNER_ID, "Collector Nova", "collector_nova")
        self.store.ensure_user(OTHER_ID, "Seller", "seller")
        self.store.add_coins(OWNER_ID, 987654321)
        self.store.add_coins(OTHER_ID, 135790)
        card = {"id": "91", "name": "Owned synthetic card", "anime": "Fixture",
                "rarity": "⚜️ Divine"}
        self.store.add_char(OWNER_ID, deepcopy(card))
        self.store.add_char(OWNER_ID, deepcopy(card))  # preserve duplicate ownership
        self.store.add_char(OTHER_ID, {"id": "92", "name": "Other owned card",
                                      "anime": "Fixture", "rarity": "⚪ Common"})
        self.assertTrue(self.store.transfer_coins(OWNER_ID, OTHER_ID, 1234)["ok"])
        self.fixed_id = self.store.add_listing(
            OTHER_ID, "Seller", {"id": "93", "name": "Fixed fixture", "rarity": "⚪ Common"}, 1200
        )
        self.active_id = self.store.add_listing(
            OTHER_ID, "Seller", {"id": "94", "name": "Active fixture", "rarity": "⚜️ Divine"},
            15000, "auction", time.time() + 86400
        )
        self.expired_id = self.store.add_listing(
            OTHER_ID, "Seller", {"id": "95", "name": "Expired fixture", "rarity": "⚜️ Divine"},
            15000, "auction", time.time() + 86400
        )
        self.assertTrue(self.store.place_bid(self.expired_id, OWNER_ID, "Collector Nova", 16000)["ok"])
        market = self.store._load("market")
        market[self.expired_id]["ends_at"] = time.time() - 3600
        self.store._u("market", market)

        self.client = web.app.test_client()
        with self.client.session_transaction() as session:
            session.update(csrf_token="old-synthetic-csrf-token", stale=True)
        login = self.client.post("/auth/webapp", json={"initData": mini_data(), "next": "/"})
        self.assertEqual(login.status_code, 200)
        self.assertTrue(login.json["ok"])
        self.assertEqual(login.json["redirect"], "/")
        self.before_first_home = self.data_snapshot(self.store)
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        with self.client.session_transaction() as session:
            self.csrf = session["csrf_token"]
            self.assertEqual(session["user_id"], OWNER_ID)
            self.assertNotIn("stale", session)
        self.assertNotEqual(self.csrf, "old-synthetic-csrf-token")
        self.headers = {"X-CSRF-Token": self.csrf}

    def removed_requests(self):
        """Use valid methods, object-shaped JSON, identity and CSRF for route probes."""
        return (
            ("POST", "/api/sell", {"char_id": "91", "price": 20000, "listing_type": "auction"}),
            ("POST", "/api/auction/bid/" + self.active_id, {"amount": 20000}),
            ("POST", "/api/buy/" + self.fixed_id, {}),
            ("POST", "/api/lucky-buy/" + self.fixed_id, {"stake": 5}),
            ("POST", "/api/transfer", {"to_id": OTHER_ID, "amount": 10}),
            ("GET", "/api/user-lookup?q=seller", None),
            ("GET", "/api/balance", None),
        )

    def request_removed_action(self, method, path, payload):
        if method == "POST":
            return self.client.post(path, json=payload, headers=self.headers)
        return self.client.get(path, headers=self.headers)

    def data_snapshot(self, store):
        # Deep-copy complete records: LocalWebDB returns references to its cache.
        return {name: deepcopy(store._load(name)) for name in ("users", "transactions", "market")}

    def test_removed_page_routes_are_gone_for_a_signed_in_user(self):
        for path in REMOVED_PAGES:
            with self.subTest(path=path):
                response = self.client.get(path, headers=self.headers, follow_redirects=False)
                self.assertIn(response.status_code, GONE_STATUSES, path)
                self.assertNotIn("Location", response.headers)

    def test_removed_user_actions_are_unavailable_with_valid_session_and_csrf(self):
        for method, path, payload in self.removed_requests():
            with self.subTest(method=method, path=path):
                response = self.request_removed_action(method, path, payload)
                self.assertIn(response.status_code, GONE_STATUSES, f"{method} {path}")
                self.assertNotIn("Location", response.headers)

    def test_home_has_no_removed_links_or_wallet_balance_for_user_or_guest(self):
        for label, client in (("signed-in", self.client), ("guest", web.app.test_client())):
            with self.subTest(viewer=label):
                response = client.get("/")
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                page = HomeMarkup()
                page.feed(html)
                for link in page.links:
                    parsed = urlsplit(link)
                    if parsed.netloc in ("", "localhost"):
                        self.assertNotIn(parsed.path.rstrip("/"), REMOVED_PAGES, link)
                self.assertNotIn("miniBalanceValue", page.ids)
                self.assertNotIn("balanceDisplay", page.ids)
                self.assertNotIn("mini-balance", page.classes)
                self.assertNotRegex(" ".join(page.text + page.labels).lower(), r"\bbalance\b")
                self.assertNotIn("/api/balance", html)
                if label == "signed-in":
                    self.assertIn("Collector Nova", " ".join(page.text))
                    self.assertNotIn(db.usd(self.store.get_balance(OWNER_ID)), html)

    def test_navigation_and_removed_actions_preserve_existing_persisted_data(self):
        before = self.data_snapshot(self.store)
        self.assertEqual(self.before_first_home, before, "first home visit changed account records")
        self.assertEqual(len(before["users"][str(OWNER_ID)]["characters"]), 2)
        self.assertGreaterEqual(len(before["transactions"]), 2)
        self.assertEqual(len(before["market"]), 3)
        self.assertTrue(before["market"][self.expired_id]["highest_bid"])
        self.assertEqual(before, self.data_snapshot(db.LocalWebDB()))

        for path in REMOVED_PAGES:
            response = self.client.get(path, headers=self.headers)
            self.assertIn(response.status_code, GONE_STATUSES, path)
        self.assertEqual(self.client.get("/").status_code, 200)
        for method, path, payload in self.removed_requests():
            response = self.request_removed_action(method, path, payload)
            self.assertIn(response.status_code, GONE_STATUSES, f"{method} {path}")
        self.assertEqual(before, self.data_snapshot(self.store), "cached account records changed")
        self.assertEqual(before, self.data_snapshot(db.LocalWebDB()), "persisted account records changed")

    def test_telegram_identity_and_login_security_remain(self):
        profile = self.client.get("/api/profile")
        self.assertEqual(profile.status_code, 200)
        self.assertTrue(profile.json["ok"])
        self.assertEqual(profile.json["first_name"], "Collector Nova")
        with self.client.session_transaction() as session:
            self.assertEqual(session["user_id"], OWNER_ID)
            self.assertEqual(session["username"], "collector_nova")

        other = web.app.test_client()
        for bad_data in (mini_data(age=86430), mini_data() + "x", "hash=invalid"):
            with self.subTest(invalid_init_data=bad_data[:30]):
                result = other.post("/auth/webapp", json={"initData": bad_data})
                self.assertEqual(result.status_code, 403)
                with other.session_transaction() as session:
                    self.assertNotIn("user_id", session)
        result = other.post("/auth/webapp", json={"initData": mini_data()},
                            headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(result.status_code, 403)
        self.assertEqual(other.get("/api/profile").status_code, 401)

        # The regular Telegram Login Widget remains independently verifiable.
        invalid_widget = widget_data()
        invalid_widget["hash"] = "0" * 64
        self.assertFalse(auth.verify_telegram_login(invalid_widget))
        self.assertFalse(auth.verify_telegram_login(widget_data(age=86430)))
        widget = other.get("/auth/telegram", query_string=widget_data())
        self.assertEqual(widget.status_code, 302)
        self.assertEqual(widget.location, "/")
        with other.session_transaction() as session:
            self.assertEqual(session["user_id"], OTHER_ID)

    def test_logout_still_requires_csrf_and_same_origin(self):
        self.assertEqual(self.client.post("/logout").status_code, 403)
        self.assertEqual(self.client.post("/logout", headers={"X-CSRF-Token": "old-synthetic-csrf-token"}).status_code, 403)
        self.assertEqual(self.client.post("/logout", headers={**self.headers, "Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(self.client.get("/api/profile").status_code, 200)
        self.assertEqual(self.client.post("/logout", headers=self.headers).status_code, 302)
        self.assertEqual(self.client.get("/api/profile").status_code, 401)

    def test_retained_pages_render_for_owner_when_features_are_enabled(self):
        self.store.set_clean_show(True)
        self.store.set_rocket_show(True)
        self.store.set_card_update_show(True)
        for path, marker in (("/clean", "clean"), ("/rocket", "rocket"),
                             ("/card-update", "card update"), ("/admin", "admin")):
            with self.subTest(path=path):
                response = self.client.get(path, follow_redirects=False)
                self.assertEqual(response.status_code, 200, path)
                self.assertEqual(response.mimetype, "text/html")
                self.assertIn(marker, response.get_data(as_text=True).lower())
        self.assertEqual(web.app.test_client().get("/admin").status_code, 403)


if __name__ == "__main__":
    unittest.main()
