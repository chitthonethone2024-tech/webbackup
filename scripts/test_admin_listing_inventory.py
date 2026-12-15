"""Regression tests for the owner-only, read-only pending listing inventory.

Run with:
    PYTHONDONTWRITEBYTECODE=1 /home/ubuntu/waifu-test-venv/bin/python -m unittest -v scripts.test_admin_listing_inventory

The page-number contract is ``listings_page``.  All storage is temporary; even
Mongo-shaped JSON fixtures are returned by a mock, not a MongoDB connection.
"""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from bson import ObjectId

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
import db


OWNER_ID = 42
SELLER_ID = 43
EXPIRED_BIDDER_ID = 44
ACTIVE_BIDDER_ID = 45
EXPIRED_AMOUNT = 16234
ACTIVE_AMOUNT = 23456
EXPIRED_AT = datetime(2021, 3, 4, 5, 6, tzinfo=timezone.utc)
ACTIVE_AT = datetime(2040, 5, 6, 7, 8, tzinfo=timezone.utc)


class AdminMarkup(HTMLParser):
    """Collect visible table rows and real anchors without executing scripts."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.links = []
        self._row = None
        self._link = None
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"script", "style"}:
            self._skip += 1
        if self._skip:
            return
        if tag == "a" and attrs.get("href"):
            self._link = {"href": attrs["href"], "attrs": attrs, "text": []}
            self.links.append(self._link)
        if tag == "tr":
            self._row = {"text": [], "attrs": [], "controls": []}
        if self._row is not None:
            self._row["attrs"].extend(str(v) for v in attrs.values() if v is not None)
            if tag in {"button", "input", "select", "form"}:
                self._row["controls"].append((tag, attrs))

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1
            return
        if not self._skip and tag == "tr" and self._row is not None:
            self._row["text"] = " ".join(" ".join(self._row["text"]).split())
            self.rows.append(self._row)
            self._row = None
        if not self._skip and tag == "a":
            self._link = None

    def handle_data(self, data):
        if not self._skip and self._row is not None:
            self._row["text"].append(data)
        if not self._skip and self._link is not None:
            self._link["text"].append(data)


def parse_page(response):
    page = AdminMarkup()
    page.feed(response.get_data(as_text=True))
    return page


def local_link_for_page(links, page_number):
    """Return an actual local /admin link for the requested inventory page."""
    for link in links:
        parts = urlsplit(link["href"])
        if parts.scheme or parts.netloc or parts.path not in ("", "/admin"):
            continue
        query = parse_qs(parts.query)
        if query.get("listings_page", [None])[0] == str(page_number):
            return "/admin" + ("?" + parts.query if parts.query else "")
        # Page 1 may be the default URL, but do not mistake an unrelated
        # site-wide Admin link or a section-only #fragment for pagination.
        label = " ".join(link["text"] + [link["attrs"].get("aria-label", "")]).lower()
        rel = link["attrs"].get("rel", "").lower().split()
        if (page_number == 1 and parts.path == "/admin" and not query and
                ("prev" in rel or "previous" in label or "page 1" in label or "first" in label)):
            return "/admin"
    return None


def oid_string(value):
    """Accept ordinary string or Mongo Extended JSON for nested ObjectIds."""
    if isinstance(value, dict):
        return value.get("$oid")
    return value


def json_datetime(value):
    """Normalize ISO, HTTP-date, timestamps, and Extended JSON date encodings."""
    if isinstance(value, dict):
        value = value.get("$date")
        if isinstance(value, dict) and "$numberLong" in value:
            value = int(value["$numberLong"]) / 1000
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    if not isinstance(value, str):
        raise AssertionError(f"Not a JSON-compatible date: {value!r}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        parsed = parsedate_to_datetime(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class AdminListingInventoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="admin-inventory-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        settings = (
            ("db.LocalWebDB._DIR", self.root),
            ("config_store._CONFIG_FILE", self.root / "config.json"),
            ("config_store._cache", None),
            ("app.is_configured", lambda: True),
            ("app._owner_id", lambda: OWNER_ID),
        )
        for target, value in settings:
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        env = patch.dict("os.environ", {
            "MONGO_URI": "", "VERCEL": "0", "MAINTENANCE_MODE": "0",
            "BOT_API_KEY": "", "SITE_TITLE": "", "SITE_SUBTITLE": "",
        })
        env.start()
        self.addCleanup(env.stop)
        testing = patch.dict(web.app.config, {"TESTING": True})
        testing.start()
        self.addCleanup(testing.stop)
        no_mongo = patch("db.MongoWebDB", side_effect=AssertionError("live MongoDB is forbidden"))
        no_mongo.start()
        self.addCleanup(no_mongo.stop)
        self.store = db.LocalWebDB()
        for target in ("db._db", "app.get_db"):
            p = patch(target, self.store) if target == "db._db" else patch(target, return_value=self.store)
            p.start()
            self.addCleanup(p.stop)

        for uid, name in ((OWNER_ID, "Owner"), (SELLER_ID, "Inventory Seller"),
                          (EXPIRED_BIDDER_ID, "Expired Bidder"),
                          (ACTIVE_BIDDER_ID, "Active Bidder")):
            self.store.ensure_user(uid, name, name.lower().replace(" ", "_"))
        self.store.add_coins(SELLER_ID, 97531)
        self.store.add_coins(EXPIRED_BIDDER_ID, 500000)
        self.store.add_coins(ACTIVE_BIDDER_ID, 700000)
        self.store.add_char(SELLER_ID, {"id": "owned-seller", "name": "Retained Seller Card", "rarity": "⚪ Common"})
        self.store.log_transaction("fixture_history", OWNER_ID, SELLER_ID, 10, {"note": "retain me"})

        # A deterministic sort puts the expired bid on page 1 and the active
        # bid on page 2.  Bid while both auctions are live, then expire one.
        self.ids = []
        now = time.time()
        for i in range(13):
            kind = "auction" if i in (0, 2, 11) else "fixed"
            lid = self.store.add_listing(
                SELLER_ID, "Inventory Seller",
                {"id": f"card-{i:02}", "name": f"Inventory Card {i:02}",
                 "anime": "Inventory Fixture", "rarity": "⚜️ Divine"},
                15000 + i, kind, ACTIVE_AT.timestamp() if kind == "auction" else None,
            )
            self.ids.append(lid)
        self.assertTrue(self.store.place_bid(self.ids[0], EXPIRED_BIDDER_ID,
                                             "Expired Bidder", EXPIRED_AMOUNT)["ok"])
        self.assertTrue(self.store.place_bid(self.ids[11], ACTIVE_BIDDER_ID,
                                             "Active Bidder", ACTIVE_AMOUNT)["ok"])
        market = self.store._load("market")
        for i, lid in enumerate(self.ids):
            market[lid]["listed_at"] = now - i * 60
        market[self.ids[0]]["ends_at"] = EXPIRED_AT.timestamp()
        self.store._u("market", market)
        self.assertEqual(self.store.get_balance(EXPIRED_BIDDER_ID), 500000 - EXPIRED_AMOUNT)
        self.assertEqual(self.store.get_balance(ACTIVE_BIDDER_ID), 700000 - ACTIVE_AMOUNT)

        self.client = web.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=OWNER_ID, first_name="Owner", username="owner")

    def snapshot(self):
        # _load returns mutable cache references; compare both cache and disk.
        names = ("market", "users", "transactions")
        persisted = db.LocalWebDB()
        return {
            "cached": {name: deepcopy(self.store._load(name)) for name in names},
            "disk": {name: deepcopy(persisted._load(name)) for name in names},
            "bytes": {name: (self.root / f"{name}.json").read_bytes() for name in names},
        }

    @contextmanager
    def assert_inventory_reads_only(self):
        before = self.snapshot()
        with patch.object(self.store, "delist_listing", wraps=self.store.delist_listing) as cancel, \
             patch.object(self.store, "close_auction", wraps=self.store.close_auction) as settle:
            try:
                yield
            finally:
                cancel.assert_not_called()
                settle.assert_not_called()
                self.assertEqual(before, self.snapshot(), "inventory read changed listings, funds, users or history")
                self.assertEqual(self.store.get_balance(EXPIRED_BIDDER_ID), 500000 - EXPIRED_AMOUNT)
                self.assertEqual(self.store.get_balance(ACTIVE_BIDDER_ID), 700000 - ACTIVE_AMOUNT)
                for index, amount in ((0, EXPIRED_AMOUNT), (11, ACTIVE_AMOUNT)):
                    self.assertEqual(self.store.get_listing(self.ids[index])["highest_bid"]["amount"], amount)

    def card_rows(self, page):
        rows = {}
        for index in range(13):
            name = f"Inventory Card {index:02}"
            matches = [row for row in page.rows if name in row["text"]]
            self.assertLessEqual(len(matches), 1, f"duplicate row for {name}")
            if matches:
                rows[index] = matches[0]
        return rows

    def assert_expiry_visible(self, row, expected):
        # Display can use a <time datetime=...>, an ISO/localized date, or an
        # epoch timestamp; require a real expiry, not merely an 'expired' label.
        content = " ".join([row["text"], *row["attrs"]])
        self.assertTrue(str(expected.year) in content or str(int(expected.timestamp())) in content,
                        f"expiry missing from row: {content}")

    def test_pages_navigate_complete_inventory_with_bid_details_and_no_writes(self):
        with self.assert_inventory_reads_only():
            baseline = self.snapshot()
            response1 = self.client.get("/admin", query_string={"listings_page": 1})
            self.assertEqual(baseline, self.snapshot(), "page 1 changed account data")
            self.assertEqual(response1.status_code, 200)
            page1 = parse_page(response1)
            rows1 = self.card_rows(page1)
            self.assertEqual(set(rows1), set(range(10)))
            forward = local_link_for_page(page1.links, 2)
            self.assertIsNotNone(forward, "page 1 must expose a navigable listings_page=2 link")

            response2 = self.client.get(forward)
            self.assertEqual(baseline, self.snapshot(), "page 2 changed account data")
            self.assertEqual(response2.status_code, 200)
            page2 = parse_page(response2)
            rows2 = self.card_rows(page2)
            self.assertEqual(set(rows2), set(range(10, 13)))
            self.assertEqual(set(rows1) | set(rows2), set(range(13)))
            self.assertFalse(set(rows1) & set(rows2))
            back = local_link_for_page(page2.links, 1)
            self.assertIsNotNone(back, "page 2 must link back to page 1")
            again = self.client.get(back)
            self.assertEqual(baseline, self.snapshot(), "return navigation changed account data")
            self.assertEqual(again.status_code, 200)
            self.assertEqual(set(self.card_rows(parse_page(again))), set(range(10)))

            for row in (*rows1.values(), *rows2.values()):
                self.assertIn("Inventory Seller", row["text"])
            self.assertIn("fixed", rows1[1]["text"].lower())
            self.assertIn("auction", rows1[2]["text"].lower())
            self.assertIn("no bids", rows1[2]["text"].lower())
            for row, bidder, amount, expiry in (
                (rows1[0], "Expired Bidder", EXPIRED_AMOUNT, EXPIRED_AT),
                (rows2[11], "Active Bidder", ACTIVE_AMOUNT, ACTIVE_AT),
            ):
                self.assertIn("auction", row["text"].lower())
                self.assertIn(bidder, row["text"])
                self.assertIn(db.usd(amount), row["text"])
                self.assert_expiry_visible(row, expiry)

    def test_local_json_includes_all_pending_listings_without_settlement(self):
        with self.assert_inventory_reads_only():
            response = self.client.get("/api/admin/listings")
            self.assertEqual(response.status_code, 200)
            body = response.get_json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["count"], 13)
            by_id = {item["_id_str"]: item for item in body["listings"]}
            self.assertEqual(set(by_id), set(self.ids))
            self.assertEqual(by_id[self.ids[0]]["highest_bid"]["amount"], EXPIRED_AMOUNT)
            self.assertEqual(by_id[self.ids[0]]["highest_bid"]["bidder_id"], EXPIRED_BIDDER_ID)
            self.assertEqual(by_id[self.ids[11]]["highest_bid"]["amount"], ACTIVE_AMOUNT)
            self.assertEqual(by_id[self.ids[11]]["highest_bid"]["bidder_id"], ACTIVE_BIDDER_ID)

    def test_owner_json_serializes_mongo_objectids_dates_and_bid(self):
        oid = ObjectId("64b100000000000000000001")
        nested_id = ObjectId("64b100000000000000000002")
        listed = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        bid_at = datetime(2026, 1, 3, 4, 5, 6, tzinfo=timezone.utc)
        document = {
            "_id": oid, "seller_id": SELLER_ID, "seller_name": "Inventory Seller",
            "char_id": "mongo-card", "char": {"id": "mongo-card", "_id": nested_id,
                "name": "Mongo Inventory Card", "anime": "Fixture", "rarity": "⚜️ Divine"},
            "price": 15000, "listing_type": "auction", "listed_at": listed,
            "ends_at": ACTIVE_AT,
            "highest_bid": {"bidder_id": ACTIVE_BIDDER_ID, "bidder_name": "Active Bidder",
                            "amount": ACTIVE_AMOUNT, "at": bid_at},
            "bidder_ids": [ACTIVE_BIDDER_ID], "views": 2,
        }
        before_doc = deepcopy(document)
        with self.assert_inventory_reads_only(), patch.object(self.store, "all_listings", return_value=[document]) as get_listings:
            response = self.client.get("/api/admin/listings")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "application/json")
            body = response.get_json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["count"], 1)
            self.assertEqual(len(body["listings"]), 1)
            listing = body["listings"][0]
            self.assertEqual(listing["_id_str"], str(oid))
            self.assertEqual(oid_string(listing["_id"]), str(oid))
            self.assertEqual(oid_string(listing["char"]["_id"]), str(nested_id))
            self.assertEqual(listing["listing_type"], "auction")
            self.assertEqual(listing["highest_bid"]["amount"], ACTIVE_AMOUNT)
            self.assertEqual(listing["highest_bid"]["bidder_id"], ACTIVE_BIDDER_ID)
            self.assertEqual(listing["highest_bid"]["bidder_name"], "Active Bidder")
            self.assertEqual(json_datetime(listing["listed_at"]), listed)
            self.assertEqual(json_datetime(listing["ends_at"]), ACTIVE_AT)
            self.assertEqual(json_datetime(listing["highest_bid"]["at"]), bid_at)
            get_listings.assert_called_once_with()
            self.assertEqual(document, before_doc, "formatting must not mutate the Mongo document")

    def test_guest_and_non_owner_cannot_view_admin_or_inventory_json(self):
        guest = web.app.test_client()
        outsider = web.app.test_client()
        with outsider.session_transaction() as session:
            session.update(user_id=SELLER_ID, first_name="Inventory Seller")
        with self.assert_inventory_reads_only(), patch.object(self.store, "all_listings", wraps=self.store.all_listings) as all_listings:
            for label, client in (("guest", guest), ("non-owner", outsider)):
                for path in ("/admin?listings_page=2", "/api/admin/listings"):
                    with self.subTest(viewer=label, path=path):
                        response = client.get(path, follow_redirects=False)
                        self.assertIn(response.status_code, (401, 403))
                        self.assertNotIn(b"Inventory Card", response.data)
                        if path.startswith("/api/") and response.is_json:
                            self.assertFalse(response.get_json().get("ok", False))
            all_listings.assert_not_called()


if __name__ == "__main__":
    unittest.main()
