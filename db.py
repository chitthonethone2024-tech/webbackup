"""
web/db.py — Sync database layer for the web marketplace.
Uses pymongo if MONGO_URI is set, otherwise a JSON-file store.
Config is read dynamically from config_store (env vars > data/config.json).
"""
from __future__ import annotations
from copy import deepcopy
import json
import hashlib
import os
import random
import re
import time
import uuid
from pathlib import Path
from threading import RLock
try:
    from web.display_cache import invalidate_display
except ModuleNotFoundError:
    from display_cache import invalidate_display

try:
    from web.web_controls import WebControls
    from web.cleaning import Cleaning
except ModuleNotFoundError:
    from web_controls import WebControls
    from cleaning import Cleaning

# ── rarity constants ──────────────────────────────────────────────────────────

RARITY_VALUE: dict[str, int] = {
    "⛩️ Universal":       11,
    "🌸 Special Edition": 10,
    "🪞 Supreme":          9,
    "✨ Cataphract":       8,
    "⚡️ CrossVerse":       7,
    "⚜️ Divine":           6,
    "💮 Mythical":         5,
    "🟡 Legend":           4,
    "🟤 Medium":           3,
    "🔵 Rare":             2,
    "⚪ Common":           1,
}

RARITY_SELL_PRICE: dict[str, int] = {
    "⛩️ Universal":       300010,
    "🌸 Special Edition":  70040,
    "🪞 Supreme":          20060,
    "✨ Cataphract":       10030,
    "⚡️ CrossVerse":        2750,
    "⚜️ Divine":            1390,
    "💮 Mythical":           760,
    "🟡 Legend":             273,
    "🟤 Medium":             110,
    "🔵 Rare":                30,
    "⚪ Common":              15,
}

MAX_SELLABLE_VALUE = 7
LIST_FEE           = 10

# Daily rarity controls are admin-managed. A limit of 0 locks a rarity;
# 999 means unlimited and therefore uses the bot's normal rarity percentage.
DAILY_RARITY_KEYS: tuple[str, ...] = (
    "⚜️ Divine",
    "⚡️ CrossVerse",
    "✨ Cataphract",
    "🪞 Supreme",
    "🌸 Special Edition",
    "⛩️ Universal",
)
DAILY_RARITY_UNLIMITED = 999
DEFAULT_DAILY_RARITY_LIMITS = {rarity: DAILY_RARITY_UNLIMITED for rarity in DAILY_RARITY_KEYS}

CARD_UPDATE_DAILY_LIMIT = 2
CARD_UPDATE_MONTHLY_LIMIT = 30


def _clean_daily_rarity_limits(raw: dict | None) -> dict[str, int]:
    raw = raw or {}
    limits = {}
    for rarity in DAILY_RARITY_KEYS:
        try:
            value = int(raw.get(rarity, DAILY_RARITY_UNLIMITED))
        except (TypeError, ValueError):
            value = DAILY_RARITY_UNLIMITED
        limits[rarity] = max(0, min(DAILY_RARITY_UNLIMITED, value))
    return limits


def _today_key() -> str:
    import datetime
    return datetime.date.today().isoformat()


def _month_key() -> str:
    import datetime
    return datetime.date.today().strftime("%Y-%m")

_PRESENCE_LOCK = RLock()


class _RocketBetConflict(Exception):
    """Abort a Rocket bet transaction when its round reservation went stale."""


def is_sellable(rarity: str) -> bool:
    return RARITY_VALUE.get(rarity, 0) <= MAX_SELLABLE_VALUE


def usd(cents: int) -> str:
    return f"${cents / 100:.2f}"


def _event_scope_key(event_id: str) -> str:
    return hashlib.sha256(str(event_id).encode("utf-8")).hexdigest()[:32]


def _event_claim_token(event_id: str, card_id: str) -> str:
    raw = f"{event_id}\0{card_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


_MAX_EVENT_DRAW_REQUESTS = 50


def _rarity_tail(value) -> str:
    label = str(value or "").strip().split()[-1].lower() if str(value or "").strip() else ""
    return "legend" if label == "legendary" else label


def _event_draw_result(user: dict, record: dict, replayed: bool = False) -> dict:
    scope = str(record.get("event_key_scope", ""))
    try:
        keys = max(0, int(((user.get("event_keys") or {}).get(scope, 0) or 0))) if scope else 0
    except (TypeError, ValueError):
        keys = 0
    try:
        balance = int(user.get("coins", 0) or 0)
    except (TypeError, ValueError):
        balance = 0
    return {
        "ok": True,
        "rewards": deepcopy(record.get("rewards", [])),
        "balance": balance,
        "event_keys": keys,
        "event_key_awarded": bool(record.get("event_key_awarded")),
        "replayed": replayed,
    }


def _ago(ts: float) -> str:
    delta = int(time.time() - ts)
    if delta < 60:    return "just now"
    if delta < 3600:  return f"{delta // 60}m ago"
    if delta < 86400: return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def _media_metadata(item):
    if not item:
        return None
    metadata = {k: v for k, v in item.items() if k != "data"}
    if not metadata.get("version") and item.get("data"):
        metadata["version"] = hashlib.sha256(item["data"].encode()).hexdigest()
    return metadata


# ── MongoDB backend ────────────────────────────────────────────────────────────

class MongoWebDB(WebControls, Cleaning):
    def __init__(self, mongo_uri: str, db_name: str):
        from pymongo import MongoClient, DESCENDING
        self._DESC = DESCENDING
        self._client = MongoClient(mongo_uri, serverSelectionTimeoutMS=6000,
                                   connectTimeoutMS=5000, socketTimeoutMS=10000, maxPoolSize=10)
        mdb = self._client[db_name]
        self._web_controls = mdb["web_controls"]
        self._users    = mdb["users"]
        self._market   = mdb["market_listings"]
        self._chars    = mdb["anime_characters"]
        self._settings = mdb["bot_settings"]
        self._tx       = mdb["transactions"]
        self._stats    = mdb["site_stats"]
        self._wheel    = mdb["wheel_config"]
        self._rocket   = mdb["rocket_game"]
        self._codes    = mdb["redeem_codes"]
        self._presence = mdb["web_presence"]
        self._card_update = mdb["card_update_config"]
        self._rarity_quota = mdb["rarity_quota"]
        self._card_update_usage = mdb["card_update_usage"]

    def get_user(self, user_id: int):
        return self._users.find_one({"id": user_id})

    def ensure_user(self, user_id: int, first_name: str, username: str):
        self._users.update_one(
            {"id": user_id},
            {"$setOnInsert": {
                "id": user_id, "coins": 0, "characters": [],
                "favorites": [], "xp": 0, "wins": 0,
            }},
            upsert=True,
        )
        self._users.update_one(
            {"id": user_id},
            {"$set": {"first_name": first_name, "username": username}},
        )
        return self._users.find_one({"id": user_id})

    def get_balance(self, user_id: int) -> int:
        doc = self._users.find_one({"id": user_id}, {"coins": 1})
        return (doc or {}).get("coins", 0)

    def add_coins(self, user_id: int, delta: int) -> int:
        doc = self._users.find_one_and_update(
            {"id": user_id},
            {"$inc": {"coins": delta}},
            return_document=True,
        )
        return (doc or {}).get("coins", 0)

    def charge_coins(self, user_id: int, amount: int) -> bool:
        """Atomically charge only when the user has enough coins."""
        amount = max(0, int(amount))
        if amount == 0:
            return True
        doc = self._users.find_one_and_update(
            {"id": user_id, "coins": {"$gte": amount}},
            {"$inc": {"coins": -amount}},
            return_document=True,
        )
        return bool(doc)

    def get_event_state(self, user_id: int, event_id: str, card_ids=()) -> dict:
        doc = self._users.find_one({"id": user_id}, {"event_keys": 1, "event_claims": 1}) or {}
        scope = _event_scope_key(event_id)
        try: keys = max(0, int((doc.get("event_keys") or {}).get(scope, 0) or 0))
        except (TypeError, ValueError): keys = 0
        tokens = set(doc.get("event_claims") or [])
        claimed = [str(card_id) for card_id in card_ids if _event_claim_token(event_id, card_id) in tokens]
        return {"keys": keys, "claimed": claimed}

    def add_event_key(self, user_id: int, event_id: str, amount: int = 1) -> int:
        amount = max(0, int(amount))
        if not amount:
            return self.get_event_state(user_id, event_id)["keys"]
        scope = _event_scope_key(event_id)
        doc = self._users.find_one_and_update(
            {"id": user_id}, {"$inc": {f"event_keys.{scope}": amount}}, return_document=True,
        )
        try: return max(0, int(((doc or {}).get("event_keys") or {}).get(scope, 0) or 0))
        except (TypeError, ValueError): return 0

    def get_event_draw_result(self, user_id: int, request_id: str):
        user = self._users.find_one(
            {"id": user_id, "event_draw_requests.request_id": request_id},
            {"coins": 1, "event_keys": 1, "event_draw_requests.$": 1},
        )
        records = (user or {}).get("event_draw_requests", [])
        return _event_draw_result(user, records[0], True) if user and records else None

    def settle_event_draw(self, user_id: int, cost: int, cash_reward: int,
                          event_id: str, key_award: int, rewards: list,
                          cards: list, request_id: str) -> dict:
        """Atomically debit, credit prizes, add cards/keys, and remember the request."""
        cost = max(0, int(cost))
        cash_reward = max(0, int(cash_reward))
        key_award = max(0, int(key_award))
        scope = _event_scope_key(event_id)
        record = {
            "request_id": str(request_id), "event_key_scope": scope,
            "event_key_awarded": bool(key_award),
            "rewards": deepcopy(rewards), "created_at": int(time.time()),
        }
        update = {
            "$inc": {"coins": cash_reward - cost},
            "$push": {"event_draw_requests": {"$each": [record], "$slice": -_MAX_EVENT_DRAW_REQUESTS}},
        }
        if key_award:
            update["$inc"][f"event_keys.{scope}"] = key_award
        if cards:
            update["$push"]["characters"] = {"$each": deepcopy(cards)}
        user = self._users.find_one_and_update(
            {"id": user_id, "coins": {"$gte": cost}, "event_draw_requests.request_id": {"$ne": str(request_id)}},
            update, return_document=True,
        )
        if user:
            return _event_draw_result(user, record)
        replay = self.get_event_draw_result(user_id, str(request_id))
        if replay:
            return replay
        return {"ok": False, "error": "Not enough wallet balance", "balance": self.get_balance(user_id)}

    def claim_event_card(self, user_id: int, event_id: str, card_id: str,
                         required_keys: int, card: dict) -> dict:
        required_keys = int(required_keys)
        if required_keys < 1:
            return {"ok": False, "error": "Invalid Event Key cost", "event_keys": self.get_event_state(user_id, event_id)["keys"]}
        scope = _event_scope_key(event_id)
        token = _event_claim_token(event_id, card_id)
        keys_path = f"event_keys.{scope}"
        doc = self._users.find_one_and_update(
            {"id": user_id, keys_path: {"$gte": required_keys}, "event_claims": {"$ne": token}},
            {"$inc": {keys_path: -required_keys}, "$addToSet": {"event_claims": token},
             "$push": {"characters": deepcopy(card)}},
            return_document=True,
        )
        if doc:
            try: keys = max(0, int(((doc.get("event_keys") or {}).get(scope, 0) or 0)))
            except (TypeError, ValueError): keys = 0
            return {"ok": True, "event_keys": keys}
        state = self.get_event_state(user_id, event_id, [card_id])
        if card_id in state["claimed"]:
            return {"ok": False, "error": "This Event Card has already been claimed", "event_keys": state["keys"]}
        return {"ok": False, "error": "Not enough Event Keys", "event_keys": state["keys"]}

    def get_harem(self, user_id: int) -> list:
        doc = self._users.find_one({"id": user_id}, {"characters": 1})
        return (doc or {}).get("characters", [])

    def remove_char(self, user_id: int, char_id: str):
        doc = self._users.find_one({"id": user_id}, {"characters": 1})
        if not doc:
            return None
        original_chars = doc.get("characters", [])
        chars = list(original_chars)
        found = next((c for c in chars if str(c.get("id")) == str(char_id)), None)
        if not found:
            return None
        idx = next(i for i, c in enumerate(chars) if str(c.get("id")) == str(char_id))
        chars.pop(idx)
        result = self._users.update_one({"id": user_id, "characters": original_chars}, {"$set": {"characters": chars}})
        return found if result.modified_count else None

    def add_char(self, user_id: int, char: dict):
        self._users.update_one({"id": user_id}, {"$push": {"characters": char}})

    def replace_char(self, user_id: int, source_id: str, target_char: dict):
        """Replace one owned card instance while preserving duplicate-card counts."""
        doc = self._users.find_one({"id": user_id}, {"characters": 1})
        if not doc:
            return None
        chars = list(doc.get("characters", []))
        index = next((i for i, c in enumerate(chars)
                      if str(c.get("id")) == str(source_id)), None)
        if index is None:
            return None
        source = chars[index]
        chars[index] = dict(target_char)
        result = self._users.update_one(
            {"id": user_id, "characters": doc.get("characters", [])},
            {"$set": {"characters": chars}},
        )
        return source if result.modified_count else None

    def find_user_by_username(self, username: str):
        username = username.lstrip("@")
        return self._users.find_one({"username": {"$regex": f"^{re.escape(username)}$", "$options": "i"}})

    def get_listings(self, skip=0, limit=20, rarity=None, search=None, listing_type=None) -> list:
        filt: dict = {}
        if listing_type == "fixed":
            filt["listing_type"] = {"$in": ["fixed", None]}
        elif listing_type:
            filt["listing_type"] = listing_type
        if rarity:
            filt["char.rarity"] = rarity
        if search:
            filt["$or"] = [
                {"char.name":  {"$regex": re.escape(search), "$options": "i"}},
                {"char.anime": {"$regex": re.escape(search), "$options": "i"}},
            ]
        return list(self._market.find(filt).sort("listed_at", self._DESC).skip(skip).limit(limit))

    def count_listings(self, rarity=None, search=None, listing_type=None) -> int:
        filt: dict = {}
        if listing_type == "fixed":
            filt["listing_type"] = {"$in": ["fixed", None]}
        elif listing_type:
            filt["listing_type"] = listing_type
        if rarity:
            filt["char.rarity"] = rarity
        if search:
            filt["$or"] = [
                {"char.name":  {"$regex": re.escape(search), "$options": "i"}},
                {"char.anime": {"$regex": re.escape(search), "$options": "i"}},
            ]
        return self._market.count_documents(filt)

    def get_listing(self, listing_id: str):
        from bson import ObjectId
        try:
            return self._market.find_one({"_id": ObjectId(listing_id)})
        except Exception:
            return self._market.find_one({"_id": listing_id})

    def add_listing(self, seller_id, seller_name, char, price, listing_type="fixed", ends_at=None) -> str:
        result = self._market.insert_one({
            "seller_id":   seller_id,
            "seller_name": seller_name,
            "char_id":     str(char["id"]),
            "char":        char,
            "price":       price,
            "listing_type": listing_type,
            "ends_at": ends_at,
            "highest_bid": None,
            "listed_at":   time.time(),
        })
        return str(result.inserted_id)

    def _delete_listing_raw(self, listing_id: str):
        from bson import ObjectId
        try:
            return self._market.find_one_and_delete({"_id": ObjectId(listing_id)})
        except Exception:
            return self._market.find_one_and_delete({"_id": listing_id})

    def get_auctions(self, now, skip=0, limit=24, bidder_id=None, expired=False):
        query = {"listing_type": "auction", "ends_at": {"$lte" if expired else "$gt": now}}
        if bidder_id is not None:
            query["$or"] = [{"highest_bid.bidder_id": bidder_id}, {"bidder_ids": bidder_id}]
        return list(self._market.find(query).sort("ends_at", 1).skip(skip).limit(limit))

    def get_auction_wins(self, user_id, skip=0, limit=10):
        limit = min(limit, max(0, 10 - skip))
        if limit <= 0:
            return []
        return list(self._tx.find({"type": "auction_sale", "from_id": user_id})
                    .sort("ts", self._DESC).skip(skip).limit(limit))

    def increment_listing_views_many(self, listing_ids):
        from bson import ObjectId
        ids = [ObjectId(value) if ObjectId.is_valid(value) else value for value in set(listing_ids)]
        self._market.update_many({"_id": {"$in": ids}}, {"$inc": {"views": 1}})

    def get_user_names(self, user_ids):
        return {doc["id"]: doc for doc in self._users.find(
            {"id": {"$in": list(user_ids)}}, {"id": 1, "first_name": 1, "username": 1})}

    def get_user_listings(self, user_id: int) -> list:
        return list(self._market.find({"seller_id": user_id}).sort("listed_at", self._DESC))

    def delist_listing(self, listing_id: str, by_admin=False):
        from bson import ObjectId
        oid = ObjectId(listing_id) if ObjectId.is_valid(listing_id) else listing_id
        def cancel(session):
            listing = self._market.find_one_and_delete({"_id": oid}, session=session)
            if not listing:
                return None
            bid = listing.get("highest_bid") or {}
            if bid.get("bidder_id"):
                refunded = self._users.update_one({"id": int(bid["bidder_id"])},
                    {"$inc": {"coins": int(bid["amount"])}}, session=session)
                if not refunded.matched_count:
                    raise ValueError("Bidder account is unavailable")
            returned = self._users.update_one({"id": listing["seller_id"]},
                {"$push": {"characters": listing["char"]}}, session=session)
            if not returned.matched_count:
                raise ValueError("Seller account is unavailable")
            self.log_transaction("delist", listing["seller_id"], listing["seller_id"], 0,
                {"char": listing["char"], "by_admin": by_admin, "listing_id": listing_id}, session=session)
            return listing
        with self._client.start_session() as session:
            return session.with_transaction(cancel)

    def buy_listing(self, listing_id: str, buyer_id: int, buyer_name: str) -> dict:
        from bson import ObjectId
        try:
            listing = self._market.find_one({"_id": ObjectId(listing_id)})
        except Exception:
            return {"ok": False, "error": "Invalid listing ID"}
        if not listing:
            return {"ok": False, "error": "Listing not found"}
        if (listing.get("listing_type") or "fixed") != "fixed":
            return {"ok": False, "error": "Use Auction to bid on this card"}
        if listing["seller_id"] == buyer_id:
            return {"ok": False, "error": "Cannot buy your own listing"}
        price = listing["price"]
        buyer = self._users.find_one({"id": buyer_id})
        if not buyer or buyer.get("coins", 0) < price:
            return {"ok": False, "error": f"Insufficient balance. Need {usd(price)}"}
        self._users.update_one({"id": buyer_id},             {"$inc": {"coins": -price}})
        self._users.update_one({"id": listing["seller_id"]}, {"$inc": {"coins":  price}})
        self.add_char(buyer_id, listing["char"])
        self._market.delete_one({"_id": ObjectId(listing_id)})
        self.log_transaction("buy", buyer_id, listing["seller_id"], price, {
            "char": listing["char"], "listing_id": listing_id,
            "buyer_name": buyer_name, "seller_name": listing["seller_name"],
        })
        return {"ok": True, "char": listing["char"], "price": price}

    def _update_listing_auction(self, listing_id: str, bid: dict):
        from bson import ObjectId
        try: self._market.update_one({"_id": ObjectId(listing_id)}, {"$set": {"highest_bid": bid}, "$addToSet": {"bidder_ids": bid["bidder_id"]}})
        except Exception: self._market.update_one({"_id": listing_id}, {"$set": {"highest_bid": bid}, "$addToSet": {"bidder_ids": bid["bidder_id"]}})
    def place_bid(self, listing_id: str, bidder_id: int, bidder_name: str, amount: int) -> dict:
        from bson import ObjectId
        oid = ObjectId(listing_id) if ObjectId.is_valid(listing_id) else listing_id
        def bid_transaction(session):
            listing = self._market.find_one({"_id": oid, "listing_type": "auction"}, session=session)
            if not listing:
                return {"ok": False, "error": "Auction not found"}
            if listing["seller_id"] == bidder_id:
                return {"ok": False, "error": "Cannot bid on your own auction"}
            if listing.get("ends_at") and time.time() >= float(listing["ends_at"]):
                return {"ok": False, "error": "Auction has ended"}
            previous = listing.get("highest_bid") or {}
            minimum = max(int(listing["price"]), int(previous.get("amount", 0)) + 1)
            if amount < minimum:
                return {"ok": False, "error": f"Bid must be at least {usd(minimum)}"}
            extra = amount - int(previous.get("amount", 0)) if previous.get("bidder_id") == bidder_id else amount
            paid = self._users.update_one({"id": bidder_id, "coins": {"$gte": extra}},
                                          {"$inc": {"coins": -extra}}, session=session)
            if not paid.modified_count:
                return {"ok": False, "error": f"Insufficient balance. Need {usd(extra)}"}
            if previous.get("bidder_id") and previous["bidder_id"] != bidder_id:
                refunded = self._users.update_one({"id": previous["bidder_id"]},
                    {"$inc": {"coins": int(previous["amount"])}}, session=session)
                if not refunded.matched_count:
                    raise ValueError("Previous bidder wallet is unavailable")
            bid = {"bidder_id": bidder_id, "bidder_name": bidder_name, "amount": amount, "at": time.time()}
            self._market.update_one({"_id": oid}, {"$set": {"highest_bid": bid},
                "$addToSet": {"bidder_ids": bidder_id}}, session=session)
            self.log_transaction("auction_bid", bidder_id, listing["seller_id"], amount,
                                 {"listing_id": listing_id, "char": listing["char"]}, session=session)
            return {"ok": True, "bid": bid}
        try:
            with self._client.start_session() as session:
                return session.with_transaction(bid_transaction)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

    def close_auction(self, listing_id: str, seller_id: int, by_admin=False) -> dict:
        from bson import ObjectId
        oid = ObjectId(listing_id) if ObjectId.is_valid(listing_id) else listing_id
        def settle(session):
            listing = self._market.find_one({"_id": oid, "listing_type": "auction"}, session=session)
            if not listing:
                return {"ok": False, "error": "Auction not found"}
            if listing["seller_id"] != seller_id and not by_admin:
                return {"ok": False, "error": "Only the seller can close this auction"}
            # Deleting within the transaction conflicts with a simultaneous bid.
            # A retry then reads the latest winning bid before crediting the seller.
            self._market.delete_one({"_id": oid}, session=session)
            bid = listing.get("highest_bid") or {}
            if not bid:
                returned = self._users.update_one({"id": listing["seller_id"]},
                    {"$push": {"characters": listing["char"]}}, session=session)
                if not returned.matched_count:
                    raise ValueError("Seller account is unavailable")
                return {"ok": True, "sold": False}
            price = int(bid["amount"])
            credited = self._users.update_one({"id": listing["seller_id"]},
                {"$inc": {"coins": price}}, session=session)
            awarded = self._users.update_one({"id": int(bid["bidder_id"])},
                {"$push": {"characters": listing["char"]}}, session=session)
            if not credited.matched_count or not awarded.matched_count:
                raise ValueError("Seller or winner account is unavailable")
            self.log_transaction("auction_sale", int(bid["bidder_id"]), listing["seller_id"], price,
                                 {"listing_id": listing_id, "char": listing["char"]}, session=session)
            return {"ok": True, "sold": True, "price": price, "char": listing["char"]}
        try:
            with self._client.start_session() as session:
                return session.with_transaction(settle)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

    def lucky_buy_listing(self, listing_id: str, buyer_id: int, buyer_name: str,
                          owner_id: int, stake: int) -> dict:
        from bson import ObjectId
        try:
            oid = ObjectId(listing_id)
        except Exception:
            return {"ok": False, "error": "Invalid listing ID"}
        listing = self._market.find_one({"_id": oid})
        if not listing:
            return {"ok": False, "error": "Listing not found"}
        if (listing.get("listing_type") or "fixed") != "fixed":
            return {"ok": False, "error": "Use Auction to bid on this card"}
        if listing.get("seller_id") == buyer_id:
            return {"ok": False, "error": "Cannot lucky-buy your own listing"}
        price = int(listing.get("price", 0))
        if price <= 0 or stake < 500:
            return {"ok": False, "error": "Lucky Buy requires at least $5.00"}
        pool_before = self.get_lucky_pool()
        debited = self._users.update_one({"id": buyer_id, "coins": {"$gte": stake}}, {"$inc": {"coins": -stake}})
        if not debited.modified_count:
            return {"ok": False, "error": "Insufficient balance for this attempt"}
        pool_after = self.add_lucky_pool(stake)
        if pool_before < price:
            self.log_transaction("lucky_stake", buyer_id, owner_id, stake, {"listing_id": listing_id, "chance": 0, "won": False, "pool": True, "pool_balance": pool_after})
            return {"ok": True, "won": False, "chance": 0, "stake": stake, "price": price, "pool_balance": pool_after, "pool_ready": False}
        boost = 0.05 if pool_before >= price else 0
        chance = min(0.75, stake / price + boost)
        won = random.random() < chance
        if not won:
            self.log_transaction("lucky_stake", buyer_id, owner_id, stake, {"listing_id": listing_id, "chance": chance, "won": False, "pool": True, "pool_balance": pool_after})
            return {"ok": True, "won": False, "chance": chance, "stake": stake, "price": price, "pool_balance": pool_after, "pool_ready": True}
        removed = self._market.delete_one({"_id": oid})
        if not removed.deleted_count:
            self.withdraw_lucky_pool(stake)
            self._users.update_one({"id": buyer_id}, {"$inc": {"coins": stake}})
            return {"ok": False, "error": "Listing changed; stake refunded"}
        if not self.withdraw_lucky_pool(price):
            self._market.insert_one(dict(listing))
            return {"ok": True, "won": False, "chance": 0, "stake": stake, "price": price, "pool_balance": self.get_lucky_pool(), "pool_ready": False}
        self._users.update_one({"id": listing["seller_id"]}, {"$inc": {"coins": price}})
        self.add_char(buyer_id, listing["char"])
        pool_final = self.get_lucky_pool()
        self.log_transaction("lucky_stake", buyer_id, owner_id, stake, {"listing_id": listing_id, "chance": chance, "won": True, "pool": True, "pool_balance": pool_final})
        self.log_transaction("lucky_payout", owner_id, listing["seller_id"], price, {"listing_id": listing_id, "buyer_id": buyer_id, "char": listing["char"], "pool": True})
        return {"ok": True, "won": True, "chance": chance, "stake": stake, "price": price, "pool_balance": pool_final, "pool_ready": True, "char": listing["char"]}

    def _mutate_admission_state(self, mutation):
        """Atomically mutate the complete MongoDB queue with versioned CAS writes."""
        from pymongo.errors import DuplicateKeyError

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            state = self._presence.find_one({"_id": "admission-state"})
            if state:
                users = {str(key): dict(value) for key, value in (state.get("users") or {}).items()}
                version = int(state.get("version", 0))
                version_filter = {"_id": "admission-state", "version": version}
                if "version" not in state:
                    version_filter = {"_id": "admission-state", "version": {"$exists": False}}
            else:
                # Import any records created by the earlier per-user schema on first use.
                users = {}
                for legacy in self._presence.find({"_id": {"$regex": "^admission-user-"}}):
                    record = dict(legacy)
                    record.pop("_id", None)
                    if record.get("user_id") is not None:
                        users[str(int(record["user_id"]))] = record
                version = 0
                version_filter = None

            result = mutation(users, time.time())
            replacement = {
                "_id": "admission-state", "version": version + 1,
                "users": users, "updated_at": time.time(),
            }
            if state:
                if self._presence.replace_one(version_filter, replacement).matched_count:
                    return result
            else:
                try:
                    self._presence.insert_one(replacement)
                    return result
                except DuplicateKeyError:
                    pass
            time.sleep(0.01 + random.random() * 0.02)

        raise TimeoutError("Could not update the shared Mini App admission state")

    @staticmethod
    def _promote_admission_waiters(users: dict, now: float, max_users: int) -> int:
        active = [record for record in users.values()
                  if record.get("status") == "active"
                  and float(record.get("expires_at", 0)) > now]
        waiters = sorted(
            (record for record in users.values()
             if record.get("status") == "waiting" and float(record.get("expires_at", 0)) > now),
            key=lambda record: (float(record.get("joined_at", 0)), int(record.get("user_id", 0))),
        )
        for waiter in waiters[:max(0, max_users - len(active))]:
            waiter.update(status="active", admitted_at=now)
            active.append(waiter)
        return len(active)

    def admission_status(self, presence_id: str, user_id: int,
                         max_users: int = 5, ttl: int = 45) -> dict:
        """Join or renew a Telegram user's FIFO place and return their status."""
        user_id = int(user_id)
        record_key = str(user_id)

        def update_queue(users, now):
            for key in list(users):
                record = users[key]
                sessions = dict(record.get("sessions") or {})
                if not sessions and record.get("presence_id"):
                    sessions[record["presence_id"]] = float(record.get("expires_at", 0))
                sessions = {session: float(expiry) for session, expiry in sessions.items()
                            if float(expiry) > now}
                if not sessions:
                    del users[key]
                else:
                    record.update(sessions=sessions, expires_at=max(sessions.values()))

            record = users.get(record_key)
            if record:
                sessions = dict(record.get("sessions") or {})
                sessions[presence_id] = now + ttl
                record.update(presence_id=presence_id, sessions=sessions,
                              expires_at=max(sessions.values()), last_seen=now)
            else:
                record = {"user_id": user_id, "presence_id": presence_id,
                          "sessions": {presence_id: now + ttl},
                          "status": "waiting", "joined_at": now,
                          "last_seen": now, "expires_at": now + ttl}
                users[record_key] = record

            active = self._promote_admission_waiters(users, now, max_users)
            waiting = sorted(
                (item for item in users.values()
                 if item.get("status") == "waiting" and float(item.get("expires_at", 0)) > now),
                key=lambda item: (float(item.get("joined_at", 0)), int(item.get("user_id", 0))),
            )
            position = next((index for index, item in enumerate(waiting, 1)
                             if int(item.get("user_id", 0)) == user_id), 0)
            return {"admitted": record.get("status") == "active", "active": active,
                    "limit": max_users, "waiting": len(waiting), "position": position}

        return self._mutate_admission_state(update_queue)

    def release_admission_presence(self, presence_id: str, max_users: int = 5,
                                   user_id: int | None = None) -> None:
        def release_and_promote(users, now):
            for key in list(users):
                record = users[key]
                if user_id is not None and int(record.get("user_id", 0)) != int(user_id):
                    continue
                sessions = dict(record.get("sessions") or {})
                if not sessions and record.get("presence_id"):
                    sessions[record["presence_id"]] = float(record.get("expires_at", 0))
                sessions.pop(presence_id, None)
                sessions = {session: float(expiry) for session, expiry in sessions.items()
                            if float(expiry) > now}
                if sessions:
                    record.update(sessions=sessions, presence_id=next(iter(sessions)),
                                  expires_at=max(sessions.values()))
                else:
                    del users[key]
            for key in list(users):
                if float(users[key].get("expires_at", 0)) <= now:
                    del users[key]
            self._promote_admission_waiters(users, now, max_users)

        self._mutate_admission_state(release_and_promote)

    def claim_presence(self, presence_id: str, user_id: int, max_users: int = 8, ttl: int = 45) -> bool:
        from pymongo import ReturnDocument
        if self.touch_presence(presence_id, ttl):
            return True
        now = time.time()
        for index in range(max_users):
            slot_id = f"slot-{index}"
            try:
                doc = self._presence.find_one_and_update(
                    {"_id": slot_id, "$or": [
                        {"active": {"$ne": True}}, {"expires_at": {"$lt": now}},
                        {"presence_id": presence_id},
                    ]},
                    {"$set": {"active": True, "presence_id": presence_id,
                              "user_id": int(user_id), "expires_at": now + ttl}},
                    upsert=True, return_document=ReturnDocument.AFTER,
                )
                if doc and doc.get("presence_id") == presence_id:
                    return True
            except Exception:
                continue
        return False

    def touch_presence(self, presence_id: str, ttl: int = 45) -> bool:
        now = time.time()
        result = self._presence.update_many(
            {"presence_id": presence_id, "active": True, "expires_at": {"$gte": now}},
            {"$set": {"expires_at": now + ttl}},
        )
        return bool(result.matched_count)

    def release_presence(self, presence_id: str) -> None:
        self._presence.update_many({"presence_id": presence_id}, {"$set": {"active": False, "expires_at": 0}})

    def active_presence_count(self) -> int:
        return self._presence.count_documents({"active": True, "expires_at": {"$gte": time.time()}})

    def transfer_coins(self, from_id, to_id, amount, from_name="", to_name="") -> dict:
        if amount <= 0:
            return {"ok": False, "error": "Amount must be positive"}
        if from_id == to_id:
            return {"ok": False, "error": "Cannot transfer to yourself"}
        if self.get_balance(from_id) < amount:
            return {"ok": False, "error": "Insufficient balance"}
        if not self._users.find_one({"id": to_id}):
            return {"ok": False, "error": "Recipient not found"}
        self._users.update_one({"id": from_id}, {"$inc": {"coins": -amount}})
        self._users.update_one({"id": to_id},   {"$inc": {"coins":  amount}})
        self.log_transaction("transfer", from_id, to_id, amount,
                             {"from_name": from_name, "to_name": to_name})
        return {"ok": True, "new_balance": self.get_balance(from_id)}

    def log_transaction(self, tx_type, from_id, to_id, amount, details=None, session=None):
        options = {"session": session} if session is not None else {}
        self._tx.insert_one({
            "type":    tx_type,
            "from_id": from_id,
            "to_id":   to_id,
            "amount":  amount,
            "details": details or {},
            "ts":      time.time(),
        }, **options)
        if tx_type == "auction_sale":
            older = list(self._tx.find({"type": "auction_sale", "from_id": from_id}, {"_id": 1}, **options)
                         .sort([("ts", -1), ("_id", -1)]).skip(10))
            if older:
                self._tx.delete_many({"type": "auction_sale", "from_id": from_id,
                                      "_id": {"$in": [row["_id"] for row in older]}}, **options)

    def get_transactions(self, user_id: int, limit=10) -> list:
        return list(
            self._tx.find({"$or": [{"from_id": user_id}, {"to_id": user_id}]})
            .sort("ts", self._DESC).limit(limit)
        )

    def increment_listing_views(self, listing_id: str):
        from bson import ObjectId
        try:
            self._market.update_one({"_id": ObjectId(listing_id)}, {"$inc": {"views": 1}})
        except Exception:
            self._market.update_one({"_id": listing_id}, {"$inc": {"views": 1}})

    def record_visit(self, ip: str):
        today = time.strftime("%Y-%m-%d")
        self._stats.update_one(
            {"_id": f"visit:{today}:{ip}"},
            {"$setOnInsert": {"date": today, "ip": ip, "ts": time.time()}},
            upsert=True,
        )

    def get_daily_visits(self, days: int = 7) -> list:
        import datetime
        result = []
        for i in range(days - 1, -1, -1):
            d = (datetime.date.today() - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
            count = self._stats.count_documents({"date": d})
            result.append({"date": d, "count": count})
        return result

    def verify_api_key(self, key: str) -> bool:
        doc  = self._settings.find_one({"_id": "web_api_keys"})
        keys = (doc or {}).get("keys", [])
        return any(k["key"] == key for k in keys)

    def get_profile(self, user_id: int):
        return self._users.find_one({"id": user_id}, {"characters": 0, "favorites": 0})

    def get_public_media(self):
        docs = {doc["_id"]: doc for doc in self._settings.find(
            {"_id": {"$in": ["site_logo", "ad_banner", "welcome_slides"]}},
            {"data": 0, "slides.data": 0})}
        # Legacy uploads have no fingerprint. Derive it read-only once per
        # display-cache fill; never rewrite shared bot settings during a GET.
        legacy = [key for key, doc in docs.items() if
                  (key != "welcome_slides" and not doc.get("version")) or
                  (key == "welcome_slides" and any(not slide.get("version") for slide in doc.get("slides", [])))]
        if legacy:
            for doc in self._settings.find({"_id": {"$in": legacy}}):
                if doc["_id"] == "welcome_slides":
                    docs[doc["_id"]] = {"slides": [_media_metadata(slide) for slide in doc.get("slides", [])]}
                else:
                    docs[doc["_id"]] = _media_metadata(doc)
        return {"logo": docs.get("site_logo"), "ad": docs.get("ad_banner"),
                "slides": docs.get("welcome_slides", {}).get("slides", [])}

    def get_logo(self, include_data=True) -> dict | None:
        if not include_data:
            return self._settings.find_one({"_id": "site_logo", "data": {"$exists": True, "$ne": ""}}, {"mime": 1})
        doc = self._settings.find_one({"_id": "site_logo"})
        if doc and doc.get("data"):
            return {"data": doc["data"], "mime": doc.get("mime", "image/jpeg")}
        return None

    @invalidate_display
    def set_logo(self, data_b64: str, mime: str) -> None:
        self._settings.update_one(
            {"_id": "site_logo"},
            {"$set": {"data": data_b64, "mime": mime, "version": hashlib.sha256(data_b64.encode()).hexdigest()}},
            upsert=True,
        )

    @invalidate_display
    def delete_logo(self) -> None:
        self._settings.delete_one({"_id": "site_logo"})

    def get_welcome_slide(self, index):
        doc = self._settings.find_one({"_id": "welcome_slides"}, {"slides": {"$slice": [index, 1]}}) or {}
        return doc.get("slides", [])[0]

    def get_welcome_slides(self, include_data=True) -> list:
        doc = self._settings.find_one({"_id": "welcome_slides"}, None if include_data else {"slides.data": 0})
        return (doc or {}).get("slides", [])

    @invalidate_display
    def set_welcome_slides(self, slides: list) -> None:
        slides = [dict(slide, version=hashlib.sha256(slide["data"].encode()).hexdigest()) for slide in slides]
        self._settings.update_one(
            {"_id": "welcome_slides"}, {"$set": {"slides": slides}}, upsert=True
        )

    @invalidate_display
    def delete_welcome_slide(self, index: int) -> None:
        slides = self.get_welcome_slides()
        if 0 <= index < len(slides):
            slides.pop(index)
            self.set_welcome_slides(slides)

    def get_lucky_pool(self) -> int:
        doc = self._settings.find_one({"_id": "lucky_pool"})
        return int((doc or {}).get("coins", 0))
    def add_lucky_pool(self, amount: int) -> int:
        self._settings.update_one({"_id": "lucky_pool"}, {"$inc": {"coins": int(amount)}}, upsert=True)
        return self.get_lucky_pool()
    def withdraw_lucky_pool(self, amount: int) -> bool:
        result = self._settings.update_one(
            {"_id": "lucky_pool", "coins": {"$gte": int(amount)}},
            {"$inc": {"coins": -int(amount)}},
        )
        return bool(result.modified_count)
    def get_ad_banner(self, include_data=True) -> dict | None:
        if not include_data:
            return self._settings.find_one({"_id": "ad_banner", "data": {"$exists": True, "$ne": ""}}, {"mime": 1})
        doc = self._settings.find_one({"_id": "ad_banner"})
        if doc and doc.get("data"):
            return {"data": doc["data"], "mime": doc.get("mime", "image/jpeg")}
        return None

    @invalidate_display
    def set_ad_banner(self, data_b64: str, mime: str) -> None:
        self._settings.update_one(
            {"_id": "ad_banner"},
            {"$set": {"data": data_b64, "mime": mime, "version": hashlib.sha256(data_b64.encode()).hexdigest()}},
            upsert=True,
        )

    @invalidate_display
    def delete_ad_banner(self) -> None:
        self._settings.delete_one({"_id": "ad_banner"})

    def all_listings(self) -> list:
        return list(self._market.find().sort("listed_at", self._DESC))

    def get_wheel_prizes(self) -> list:
        doc = self._wheel.find_one({"_id": "prizes"})
        return (doc or {}).get("prizes", [])

    def save_wheel_prizes(self, prizes: list) -> None:
        self._wheel.update_one({"_id": "prizes"}, {"$set": {"prizes": prizes}}, upsert=True)

    def get_wheel_show(self) -> bool:
        doc = self._wheel.find_one({"_id": "config"})
        return bool((doc or {}).get("show", False))

    @invalidate_display
    def set_wheel_show(self, show: bool) -> None:
        self._wheel.update_one({"_id": "config"}, {"$set": {"show": bool(show)}}, upsert=True)

    def get_card_update_show(self) -> bool:
        return bool((self._card_update.find_one({"_id": "config"}) or {}).get("show", False))

    @invalidate_display
    def set_card_update_show(self, show: bool) -> None:
        self._card_update.update_one({"_id": "config"}, {"$set": {"show": bool(show)}}, upsert=True)

    def get_card_update_usage(self, user_id: int) -> dict:
        today = _today_key()
        month = _month_key()
        key = str(user_id)
        doc = self._card_update_usage.find_one({"_id": key}) or {}
        if doc.get("date") != today or doc.get("month") != month:
            self._card_update_usage.update_one(
                {"_id": key},
                {"$set": {"date": today, "month": month, "daily_used": 0, "monthly_used": 0}},
                upsert=True,
            )
            doc = {"date": today, "month": month, "daily_used": 0, "monthly_used": 0}
        return {"date": today, "month": month,
                "daily_used": int(doc.get("daily_used", 0)),
                "monthly_used": int(doc.get("monthly_used", 0)),
                "daily_limit": CARD_UPDATE_DAILY_LIMIT,
                "monthly_limit": CARD_UPDATE_MONTHLY_LIMIT}

    def consume_card_update(self, user_id: int) -> tuple[bool, dict]:
        status = self.get_card_update_usage(user_id)
        if status["daily_used"] >= CARD_UPDATE_DAILY_LIMIT or status["monthly_used"] >= CARD_UPDATE_MONTHLY_LIMIT:
            return False, status
        result = self._card_update_usage.update_one(
            {"_id": str(user_id), "date": status["date"], "month": status["month"],
             "daily_used": {"$lt": CARD_UPDATE_DAILY_LIMIT},
             "monthly_used": {"$lt": CARD_UPDATE_MONTHLY_LIMIT}},
            {"$inc": {"daily_used": 1, "monthly_used": 1}},
            upsert=True,
        )
        if not result.modified_count:
            return False, self.get_card_update_usage(user_id)
        return True, self.get_card_update_usage(user_id)

    def refund_card_update(self, user_id: int) -> dict:
        status = self.get_card_update_usage(user_id)
        self._card_update_usage.update_one(
            {"_id": str(user_id), "date": status["date"], "month": status["month"],
             "daily_used": {"$gt": 0}, "monthly_used": {"$gt": 0}},
            {"$inc": {"daily_used": -1, "monthly_used": -1}},
        )
        return self.get_card_update_usage(user_id)

    def get_daily_rarity_quota(self) -> dict:
        today = _today_key()
        doc = self._rarity_quota.find_one({"_id": "daily"}) or {}
        limits = _clean_daily_rarity_limits(doc.get("limits"))
        used = {rarity: max(0, int((doc.get("used") or {}).get(rarity, 0))) for rarity in DAILY_RARITY_KEYS}
        if doc.get("date") != today:
            used = {rarity: 0 for rarity in DAILY_RARITY_KEYS}
            self._rarity_quota.update_one(
                {"_id": "daily"},
                {"$set": {"date": today, "limits": limits, "used": used}},
                upsert=True,
            )
        return {"date": today, "limits": limits, "used": used}

    def set_daily_rarity_limits(self, limits: dict) -> dict:
        clean = _clean_daily_rarity_limits(limits)
        today = _today_key()
        doc = self._rarity_quota.find_one({"_id": "daily"}) or {}
        used = {rarity: max(0, int((doc.get("used") or {}).get(rarity, 0))) for rarity in DAILY_RARITY_KEYS}
        if doc.get("date") != today:
            used = {rarity: 0 for rarity in DAILY_RARITY_KEYS}
        self._rarity_quota.update_one(
            {"_id": "daily"},
            {"$set": {"date": today, "limits": clean, "used": used}},
            upsert=True,
        )
        return {"date": today, "limits": clean, "used": used}

    def claim_daily_rarity(self, rarity: str) -> bool:
        if rarity not in DAILY_RARITY_KEYS:
            return False
        status = self.get_daily_rarity_quota()
        limit = status["limits"].get(rarity, 0)
        if limit == DAILY_RARITY_UNLIMITED:
            return True
        result = self._rarity_quota.update_one(
            {"_id": "daily", "date": status["date"], f"limits.{rarity}": limit, f"used.{rarity}": {"$lt": limit}},
            {"$inc": {f"used.{rarity}": 1}},
        )
        return bool(result.modified_count)

    def release_daily_rarity(self, rarity: str) -> None:
        """Refund one previously claimed finite rarity quota slot."""
        if rarity not in DAILY_RARITY_KEYS:
            return
        status = self.get_daily_rarity_quota()
        if status["limits"].get(rarity, 0) == DAILY_RARITY_UNLIMITED:
            return
        self._rarity_quota.update_one(
            {"_id": "daily", "date": status["date"], f"used.{rarity}": {"$gt": 0}},
            {"$inc": {f"used.{rarity}": -1}},
        )

    def get_rocket_show(self) -> bool:
        return bool((self._rocket.find_one({"_id": "config"}) or {}).get("show", False))
    @invalidate_display
    def set_rocket_show(self, show: bool) -> None:
        self._rocket.update_one({"_id": "config"}, {"$set": {"show": bool(show)}}, upsert=True)
    def get_rocket_pool(self) -> int:
        return int((self._rocket.find_one({"_id": "pool"}) or {}).get("coins", 0))
    def add_rocket_pool(self, amount: int) -> int:
        self._rocket.update_one({"_id": "pool"}, {"$inc": {"coins": int(amount)}}, upsert=True)
        return self.get_rocket_pool()
    def withdraw_rocket_pool(self, amount: int) -> bool:
        r = self._rocket.update_one({"_id": "pool", "coins": {"$gte": int(amount)}}, {"$inc": {"coins": -int(amount)}})
        return bool(r.modified_count)
    def get_rocket_state(self) -> dict:
        return self._rocket.find_one({"_id": "round"}) or {}
    def set_rocket_state(self, state: dict) -> None:
        self._rocket.update_one({"_id": "round"}, {"$set": {**state, "_id": "round"}}, upsert=True)
    def place_rocket_bet(self, user_id: int, amount: int, round_id: str) -> dict:
        """Conditionally debit the shared wallet and commit the Rocket bet atomically."""
        user_id, amount, uid = int(user_id), int(amount), str(int(user_id))
        if amount <= 0:
            return {"ok": False, "error": "Enter a valid bet amount", "status": 400}

        def failure(state):
            if not round_id or (state or {}).get("round_id") != round_id:
                return {"ok": False, "error": "Round changed. Please try again.", "status": 409}
            if state.get("phase") not in ("WAITING", "BETTING_OPEN"):
                return {"ok": False, "error": "Betting is closed", "status": 409}
            if (state.get("bets") or {}).get(uid):
                return {"ok": False, "error": "You already placed a bet", "status": 409}
            return None

        def place(session):
            current = self._rocket.find_one({"_id": "round"}, session=session) or {}
            invalid = failure(current)
            if invalid:
                return invalid
            debit = self._users.update_one(
                {"id": user_id, "coins": {"$gte": amount}},
                {"$inc": {"coins": -amount}}, session=session,
            )
            if not debit.modified_count:
                return {"ok": False, "error": "Insufficient balance", "status": 400}
            bet = {"amount": amount, "status": "ACTIVE"}
            reserved = self._rocket.update_one(
                {"_id": "round", "round_id": round_id,
                 "phase": {"$in": ["WAITING", "BETTING_OPEN"]},
                 f"bets.{uid}": {"$exists": False}},
                {"$set": {f"bets.{uid}": bet}}, session=session,
            )
            if not reserved.modified_count:
                # Raising aborts the wallet debit; a normal return would commit it.
                raise _RocketBetConflict()
            self._rocket.update_one(
                {"_id": "pool"}, {"$inc": {"coins": amount}},
                upsert=True, session=session,
            )
            return {"ok": True, "bet": bet}

        try:
            with self._client.start_session() as session:
                return session.with_transaction(place)
        except _RocketBetConflict:
            # A competing round transition/bet won the write race. The transaction
            # has been aborted; reread only to preserve the route's normal error.
            invalid = failure(self.get_rocket_state())
            return invalid or {"ok": False, "error": "Betting is closed", "status": 409}

    def pay_rocket_cashout(self, user_id, state, multiplier):
        """Commit wallet, pool and bet together on Atlas/replica sets."""
        uid, round_id = str(user_id), state["round_id"]
        def pay(session):
            current = self._rocket.find_one({"_id": "round", "round_id": round_id}, session=session)
            bet = (current or {}).get("bets", {}).get(uid)
            if bet and bet.get("status") == "CASHED_OUT":
                return bet
            if not bet or bet.get("status") != "ACTIVE" or current.get("phase") != "RUNNING":
                raise ValueError("No active bet in this round")
            payout = int(round(int(bet["amount"]) * multiplier))
            pool = self._rocket.update_one({"_id": "pool", "coins": {"$gte": payout}},
                                           {"$inc": {"coins": -payout}}, session=session)
            if not pool.modified_count:
                return None
            wallet = self._users.update_one({"id": user_id}, {"$inc": {"coins": payout}}, session=session)
            if not wallet.matched_count:
                raise ValueError("Player wallet is unavailable")
            result = {**bet, "status": "CASHED_OUT", "multiplier": multiplier, "payout": payout}
            self._rocket.update_one({"_id": "round", "round_id": round_id},
                                    {"$set": {f"bets.{uid}": result}}, session=session)
            return result
        with self._client.start_session() as session:
            return session.with_transaction(pay)

    def get_redeem_codes(self) -> list:
        docs = list(self._codes.find({}, {"code": 1, "limit": 1, "uses": 1, "created_at": 1}))
        for d in docs:
            d["id"] = str(d.pop("_id", ""))
        return docs

    def add_redeem_code(self, code: str, limit: int) -> str:
        r = self._codes.insert_one({
            "code": code.upper().strip(), "limit": int(limit),
            "uses": 0, "created_at": time.time(),
        })
        return str(r.inserted_id)

    def delete_redeem_code(self, code_id: str) -> None:
        from bson import ObjectId
        try:
            self._codes.delete_one({"_id": ObjectId(code_id)})
        except Exception:
            pass

    def use_redeem_code(self, code_text: str, user_id: int) -> tuple:
        # One atomic condition handles both the shared quota and per-user claim.
        uid = str(int(user_id))
        canonical = self._codes.find_one({"code": code_text.upper().strip()}, {"_id": 1}, sort=[("_id", 1)])
        if not canonical:
            return None, "Invalid secret code"
        doc = self._codes.find_one_and_update(
            {"_id": canonical["_id"], "used_by": {"$ne": uid},
             "$expr": {"$or": [
                 {"$lte": [{"$ifNull": ["$limit", 0]}, 0]},
                 {"$lt": [{"$ifNull": ["$uses", 0]}, "$limit"]}]}},
            {"$inc": {"uses": 1}, "$addToSet": {"used_by": uid}},
            return_document=True)
        if doc:
            return doc, None
        return None, "Invalid code, already used by you, or usage limit reached"

    def get_char_by_id(self, char_id: str):
        try:
            c = self._chars.find_one({"id": int(char_id)})
            if not c:
                c = self._chars.find_one({"id": str(char_id)})
            return c
        except Exception:
            return None

    def get_chars_by_rarity(self, rarity: str) -> list:
        label = str(rarity or "").strip().split()[-1]
        pattern = r"(?:Legend|Legendary)$" if label.lower() in {"legend", "legendary"} else re.escape(label) + r"$"
        return list(self._chars.find({"rarity": {"$regex": pattern, "$options": "i"}}))

    def get_event_draw_characters(self, rarities, card_ids) -> list:
        queries = []
        for rarity in set(rarities or []):
            label = str(rarity or "").strip().split()[-1] if str(rarity or "").strip() else ""
            if label:
                pattern = r"(?:Legend|Legendary)$" if label.lower() in {"legend", "legendary"} else re.escape(label) + r"$"
                queries.append({"rarity": {"$regex": pattern, "$options": "i"}})
        ids = set()
        for card_id in card_ids or []:
            value = str(card_id).strip()
            if value:
                ids.add(value)
                try: ids.add(int(value))
                except (TypeError, ValueError): pass
        if ids:
            queries.append({"id": {"$in": list(ids)}})
        if not queries:
            return []
        return list(self._chars.find({"$or": queries}))

    def top_users(self, limit=50) -> list:
        return list(
            self._users.find(
                {},
                {"id": 1, "first_name": 1, "username": 1, "coins": 1, "characters": 1},
            ).sort("coins", self._DESC).limit(limit)
        )


# ── JSON-file fallback ────────────────────────────────────────────────────────

class LocalWebDB(WebControls, Cleaning):
    _DIR = Path("data")

    def __init__(self):
        self._DIR.mkdir(exist_ok=True)
        self._cache: dict[str, dict] = {}

    def _load(self, name: str) -> dict:
        if name not in self._cache:
            p = self._DIR / f"{name}.json"
            self._cache[name] = json.loads(p.read_text()) if p.exists() else {}
        return self._cache[name]

    def _save(self, name: str):
        p = self._DIR / f"{name}.json"
        p.write_text(json.dumps(self._cache[name], indent=2, default=str))

    def _u(self, name: str, data: dict):
        self._cache[name] = data
        self._save(name)

    def get_user(self, user_id: int):
        return self._load("users").get(str(user_id))

    def ensure_user(self, user_id: int, first_name: str, username: str):
        users = self._load("users")
        k = str(user_id)
        if k not in users:
            users[k] = {"id": user_id, "coins": 0, "characters": [], "favorites": [], "xp": 0, "wins": 0}
        users[k].update({"first_name": first_name, "username": username})
        self._u("users", users)
        return users[k]

    def get_balance(self, user_id: int) -> int:
        return (self.get_user(user_id) or {}).get("coins", 0)

    def add_coins(self, user_id: int, delta: int) -> int:
        with _PRESENCE_LOCK:
            users = self._load("users")
            k = str(user_id)
            if k not in users:
                users[k] = {"id": user_id, "coins": 0, "characters": []}
            users[k]["coins"] = users[k].get("coins", 0) + delta
            self._u("users", users)
            return users[k]["coins"]

    def charge_coins(self, user_id: int, amount: int) -> bool:
        """Atomically charge only when the user has enough coins."""
        amount = max(0, int(amount))
        with _PRESENCE_LOCK:
            users = self._load("users")
            k = str(user_id)
            if k not in users:
                users[k] = {"id": user_id, "coins": 0, "characters": []}
            if int(users[k].get("coins", 0) or 0) < amount:
                return False
            users[k]["coins"] = int(users[k].get("coins", 0) or 0) - amount
            self._u("users", users)
            return True

    def get_event_state(self, user_id: int, event_id: str, card_ids=()) -> dict:
        with _PRESENCE_LOCK:
            user = self._load("users").get(str(user_id), {})
            scope = _event_scope_key(event_id)
            try: keys = max(0, int((user.get("event_keys") or {}).get(scope, 0) or 0))
            except (TypeError, ValueError): keys = 0
            tokens = set(user.get("event_claims") or [])
            claimed = [str(card_id) for card_id in card_ids if _event_claim_token(event_id, card_id) in tokens]
            return {"keys": keys, "claimed": claimed}

    def add_event_key(self, user_id: int, event_id: str, amount: int = 1) -> int:
        amount = max(0, int(amount))
        scope = _event_scope_key(event_id)
        with _PRESENCE_LOCK:
            users = self._load("users")
            user = users.get(str(user_id))
            if user is None:
                return 0
            keys = user.setdefault("event_keys", {})
            keys[scope] = max(0, int(keys.get(scope, 0) or 0)) + amount
            self._u("users", users)
            return keys[scope]

    def get_event_draw_result(self, user_id: int, request_id: str):
        with _PRESENCE_LOCK:
            user = self._load("users").get(str(user_id))
            if not user:
                return None
            record = next((item for item in user.get("event_draw_requests", [])
                           if isinstance(item, dict) and item.get("request_id") == str(request_id)), None)
            return _event_draw_result(user, record, True) if record else None

    def settle_event_draw(self, user_id: int, cost: int, cash_reward: int,
                          event_id: str, key_award: int, rewards: list,
                          cards: list, request_id: str) -> dict:
        """Atomically debit, credit prizes, add cards/keys, and remember the request."""
        cost = max(0, int(cost))
        cash_reward = max(0, int(cash_reward))
        key_award = max(0, int(key_award))
        scope = _event_scope_key(event_id)
        with _PRESENCE_LOCK:
            users = self._load("users")
            user = users.get(str(user_id))
            if not user:
                return {"ok": False, "error": "User wallet is unavailable", "balance": 0}
            prior = next((item for item in user.get("event_draw_requests", [])
                          if isinstance(item, dict) and item.get("request_id") == str(request_id)), None)
            if prior:
                return _event_draw_result(user, prior, True)
            try: balance = int(user.get("coins", 0) or 0)
            except (TypeError, ValueError): balance = 0
            if balance < cost:
                return {"ok": False, "error": "Not enough wallet balance", "balance": balance}
            user["coins"] = balance + cash_reward - cost
            if cards:
                user.setdefault("characters", []).extend(deepcopy(cards))
            keys = user.setdefault("event_keys", {})
            keys[scope] = max(0, int(keys.get(scope, 0) or 0)) + key_award
            record = {
                "request_id": str(request_id), "event_key_scope": scope,
                "event_key_awarded": bool(key_award),
                "rewards": deepcopy(rewards), "created_at": int(time.time()),
            }
            history = user.setdefault("event_draw_requests", [])
            history.append(record)
            user["event_draw_requests"] = history[-_MAX_EVENT_DRAW_REQUESTS:]
            self._u("users", users)
            return _event_draw_result(user, record)

    def claim_event_card(self, user_id: int, event_id: str, card_id: str,
                         required_keys: int, card: dict) -> dict:
        required_keys = int(required_keys)
        if required_keys < 1:
            return {"ok": False, "error": "Invalid Event Key cost", "event_keys": self.get_event_state(user_id, event_id)["keys"]}
        token = _event_claim_token(event_id, card_id)
        with _PRESENCE_LOCK:
            users = self._load("users")
            user = users.get(str(user_id))
            if user is None:
                return {"ok": False, "error": "User wallet is unavailable", "event_keys": 0}
            claims = user.setdefault("event_claims", [])
            keys_map = user.setdefault("event_keys", {})
            scope = _event_scope_key(event_id)
            keys = max(0, int(keys_map.get(scope, 0) or 0))
            if token in claims:
                return {"ok": False, "error": "This Event Card has already been claimed", "event_keys": keys}
            if keys < required_keys:
                return {"ok": False, "error": "Not enough Event Keys", "event_keys": keys}
            keys_map[scope] = keys - required_keys
            claims.append(token)
            user.setdefault("characters", []).append(deepcopy(card))
            self._u("users", users)
            return {"ok": True, "event_keys": keys_map[scope]}

    def get_harem(self, user_id: int) -> list:
        return (self.get_user(user_id) or {}).get("characters", [])

    def remove_char(self, user_id: int, char_id: str):
        users = self._load("users")
        k = str(user_id)
        if k not in users:
            return None
        chars = users[k].get("characters", [])
        found = next((c for c in chars if str(c.get("id")) == str(char_id)), None)
        if not found:
            return None
        idx = next(i for i, c in enumerate(chars) if str(c.get("id")) == str(char_id))
        chars.pop(idx)
        users[k]["characters"] = chars
        self._u("users", users)
        return found

    def add_char(self, user_id: int, char: dict):
        users = self._load("users")
        k = str(user_id)
        if k not in users:
            users[k] = {"id": user_id, "coins": 0, "characters": []}
        users[k].setdefault("characters", []).append(char)
        self._u("users", users)

    def replace_char(self, user_id: int, source_id: str, target_char: dict):
        """Replace one owned card instance while preserving duplicate-card counts."""
        users = self._load("users")
        k = str(user_id)
        user = users.get(k)
        if not user:
            return None
        chars = user.get("characters", [])
        index = next((i for i, c in enumerate(chars)
                      if str(c.get("id")) == str(source_id)), None)
        if index is None:
            return None
        source = chars[index]
        chars[index] = dict(target_char)
        user["characters"] = chars
        self._u("users", users)
        return source

    def find_user_by_username(self, username: str):
        username = username.lstrip("@").lower()
        for u in self._load("users").values():
            if (u.get("username") or "").lower() == username:
                return u
        return None

    def _all_listings(self) -> list:
        items = list(self._load("market").values())
        items.sort(key=lambda x: x.get("listed_at", 0), reverse=True)
        return items

    def get_listings(self, skip=0, limit=20, rarity=None, search=None, listing_type=None) -> list:
        items = self._all_listings()
        if listing_type:
            items = [i for i in items if (i.get("listing_type") or "fixed") == listing_type]
        if rarity:
            items = [i for i in items if i.get("char", {}).get("rarity") == rarity]
        if search:
            s = search.lower()
            items = [i for i in items if
                     s in i.get("char", {}).get("name",  "").lower() or
                     s in i.get("char", {}).get("anime", "").lower()]
        return items[skip:skip + limit]

    def count_listings(self, rarity=None, search=None, listing_type=None) -> int:
        return len(self.get_listings(0, 999999, rarity, search, listing_type))

    def get_listing(self, listing_id: str):
        return self._load("market").get(listing_id)

    def add_listing(self, seller_id, seller_name, char, price, listing_type="fixed", ends_at=None) -> str:
        market = self._load("market")
        lid    = uuid.uuid4().hex
        market[lid] = {
            "_id": lid, "seller_id": seller_id, "seller_name": seller_name,
            "char_id": str(char["id"]), "char": char,
            "price": price, "listing_type": listing_type, "ends_at": ends_at,
            "highest_bid": None, "listed_at": time.time(),
        }
        self._u("market", market)
        return lid

    def _pop_listing(self, listing_id: str):
        market = self._load("market")
        item   = market.pop(listing_id, None)
        if item:
            self._u("market", market)
        return item

    def get_auctions(self, now, skip=0, limit=24, bidder_id=None, expired=False):
        items = [item for item in self._load("market").values()
                 if item.get("listing_type") == "auction" and item.get("ends_at")
                 and ((float(item["ends_at"]) <= now) if expired else (float(item["ends_at"]) > now))
                 and (bidder_id is None or (item.get("highest_bid") or {}).get("bidder_id") == bidder_id
                      or bidder_id in item.get("bidder_ids", []))]
        return sorted(items, key=lambda item: item["ends_at"])[skip:skip + limit]

    def get_auction_wins(self, user_id, skip=0, limit=10):
        limit = min(limit, max(0, 10 - skip))
        if limit <= 0:
            return []
        items = [tx for tx in self._load("transactions").values()
                 if tx.get("type") == "auction_sale" and tx.get("from_id") == user_id]
        return sorted(items, key=lambda tx: tx.get("ts", 0), reverse=True)[skip:skip + limit]

    def increment_listing_views_many(self, listing_ids):
        market = self._load("market")
        for lid in set(listing_ids):
            if lid in market:
                market[lid]["views"] = market[lid].get("views", 0) + 1
        self._u("market", market)

    def get_user_names(self, user_ids):
        return {uid: self.get_profile(uid) for uid in user_ids}

    def get_user_listings(self, user_id: int) -> list:
        return sorted(
            [v for v in self._load("market").values() if v.get("seller_id") == user_id],
            key=lambda x: x.get("listed_at", 0), reverse=True,
        )

    def delist_listing(self, listing_id: str, by_admin=False):
        with _PRESENCE_LOCK:
            listing = self._pop_listing(listing_id)
            if listing:
                bid = listing.get("highest_bid") or {}
                if bid.get("bidder_id"):
                    self.add_coins(int(bid["bidder_id"]), int(bid.get("amount", 0)))
                self.add_char(listing["seller_id"], listing["char"])
                self.log_transaction("delist", listing["seller_id"], listing["seller_id"], 0,
                                     {"char": listing["char"], "by_admin": by_admin})
            return listing

    def buy_listing(self, listing_id: str, buyer_id: int, buyer_name: str) -> dict:
        listing = self.get_listing(listing_id)
        if not listing:
            return {"ok": False, "error": "Listing not found"}
        if (listing.get("listing_type") or "fixed") != "fixed":
            return {"ok": False, "error": "Use Auction to bid on this card"}
        if listing["seller_id"] == buyer_id:
            return {"ok": False, "error": "Cannot buy your own listing"}
        price = listing["price"]
        if self.get_balance(buyer_id) < price:
            return {"ok": False, "error": f"Insufficient balance. Need {usd(price)}"}
        self.add_coins(buyer_id, -price)
        self.add_coins(listing["seller_id"], price)
        self.add_char(buyer_id, listing["char"])
        self._pop_listing(listing_id)
        self.log_transaction("buy", buyer_id, listing["seller_id"], price, {
            "char": listing["char"], "listing_id": listing_id,
            "buyer_name": buyer_name, "seller_name": listing["seller_name"],
        })
        return {"ok": True, "char": listing["char"], "price": price}

    def _update_listing_auction(self, listing_id: str, bid: dict):
        market = self._load("market")
        if listing_id in market:
            market[listing_id]["highest_bid"] = bid
            bidders = market[listing_id].setdefault("bidder_ids", [])
            if bid["bidder_id"] not in bidders:
                bidders.append(bid["bidder_id"])
            self._u("market", market)
    def place_bid(self, listing_id: str, bidder_id: int, bidder_name: str, amount: int) -> dict:
        with _PRESENCE_LOCK:
            listing = self.get_listing(listing_id)
            if not listing or listing.get("listing_type", "fixed") != "auction":
                return {"ok": False, "error": "Auction not found"}
            if listing.get("seller_id") == bidder_id:
                return {"ok": False, "error": "Cannot bid on your own auction"}
            if listing.get("ends_at") and time.time() >= float(listing["ends_at"]):
                return {"ok": False, "error": "Auction has ended"}
            previous = listing.get("highest_bid") or {}
            minimum = max(int(listing.get("price", 0)), int(previous.get("amount", 0)) + 1)
            if amount < minimum:
                return {"ok": False, "error": f"Bid must be at least {usd(minimum)}"}
            previous_reserved = int(previous.get("amount", 0)) if previous.get("bidder_id") != bidder_id else 0
            extra = amount - int(previous.get("amount", 0)) if previous.get("bidder_id") == bidder_id else amount
            if self.get_balance(bidder_id) < extra:
                return {"ok": False, "error": f"Insufficient balance. Need {usd(extra)}"}
            self.add_coins(bidder_id, -extra)
            if previous.get("bidder_id") and previous.get("bidder_id") != bidder_id:
                self.add_coins(previous["bidder_id"], int(previous.get("amount", 0)))
            bid = {"bidder_id": bidder_id, "bidder_name": bidder_name, "amount": amount, "at": time.time()}
            self._update_listing_auction(listing_id, bid)
            self.log_transaction("auction_bid", bidder_id, listing["seller_id"], amount, {"listing_id": listing_id, "char": listing["char"]})
            return {"ok": True, "bid": bid}

    def close_auction(self, listing_id: str, seller_id: int, by_admin=False) -> dict:
        with _PRESENCE_LOCK:
            listing = self.get_listing(listing_id)
            if not listing or listing.get("listing_type", "fixed") != "auction":
                return {"ok": False, "error": "Auction not found"}
            if listing.get("seller_id") != seller_id and not by_admin:
                return {"ok": False, "error": "Only the seller can close this auction"}
            bid = listing.get("highest_bid") or {}
            if not bid:
                removed = self._pop_listing(listing_id)
                if removed:
                    self.add_char(removed["seller_id"], removed["char"])
                return {"ok": bool(removed), "sold": False}
            removed = self._pop_listing(listing_id)
            if not removed:
                return {"ok": False, "error": "Auction changed; try again"}
            self.add_coins(removed["seller_id"], int(bid["amount"]))
            self.add_char(int(bid["bidder_id"]), removed["char"])
            self.log_transaction("auction_sale", int(bid["bidder_id"]), removed["seller_id"], int(bid["amount"]), {"listing_id": listing_id, "char": removed["char"]})
            return {"ok": True, "sold": True, "price": int(bid["amount"]), "char": removed["char"]}

    def lucky_buy_listing(self, listing_id: str, buyer_id: int, buyer_name: str,
                          owner_id: int, stake: int) -> dict:
        listing = self.get_listing(listing_id)
        if not listing:
            return {"ok": False, "error": "Listing not found"}
        if (listing.get("listing_type") or "fixed") != "fixed":
            return {"ok": False, "error": "Use Auction to bid on this card"}
        if listing.get("seller_id") == buyer_id:
            return {"ok": False, "error": "Cannot lucky-buy your own listing"}
        price = int(listing.get("price", 0))
        if price <= 0 or stake < 500:
            return {"ok": False, "error": "Lucky Buy requires at least $5.00"}
        pool_before = self.get_lucky_pool()
        if self.get_balance(buyer_id) < stake:
            return {"ok": False, "error": "Insufficient balance for this attempt"}
        self.add_coins(buyer_id, -stake)
        pool_after = self.add_lucky_pool(stake)
        if pool_before < price:
            self.log_transaction("lucky_stake", buyer_id, owner_id, stake, {"listing_id": listing_id, "chance": 0, "won": False, "pool": True, "pool_balance": pool_after})
            return {"ok": True, "won": False, "chance": 0, "stake": stake, "price": price, "pool_balance": pool_after, "pool_ready": False}
        boost = 0.05 if pool_before >= price else 0
        chance = min(0.75, stake / price + boost)
        won = random.random() < chance
        if not won:
            self.log_transaction("lucky_stake", buyer_id, owner_id, stake, {"listing_id": listing_id, "chance": chance, "won": False, "pool": True, "pool_balance": pool_after})
            return {"ok": True, "won": False, "chance": chance, "stake": stake, "price": price, "pool_balance": pool_after, "pool_ready": True}
        removed = self._pop_listing(listing_id)
        if not removed:
            self.withdraw_lucky_pool(stake)
            self.add_coins(buyer_id, stake)
            return {"ok": False, "error": "Listing changed; stake refunded"}
        if not self.withdraw_lucky_pool(price):
            market = self._load("market")
            market[listing_id] = listing
            self._u("market", market)
            return {"ok": True, "won": False, "chance": 0, "stake": stake, "price": price, "pool_balance": self.get_lucky_pool(), "pool_ready": False}
        self.add_coins(listing["seller_id"], price)
        self.add_char(buyer_id, listing["char"])
        pool_final = self.get_lucky_pool()
        self.log_transaction("lucky_stake", buyer_id, owner_id, stake, {"listing_id": listing_id, "chance": chance, "won": True, "pool": True, "pool_balance": pool_final})
        self.log_transaction("lucky_payout", owner_id, listing["seller_id"], price, {"listing_id": listing_id, "buyer_id": buyer_id, "char": listing["char"], "pool": True})
        return {"ok": True, "won": True, "chance": chance, "stake": stake, "price": price, "pool_balance": pool_final, "pool_ready": True, "char": listing["char"]}

    def _promote_admission_waiters_locked(self, records: dict, now: float, max_users: int) -> int:
        active = [item for key, item in records.items()
                  if key.startswith("admission-user-") and item.get("status") == "active"
                  and float(item.get("expires_at", 0)) > now]
        waiters = sorted(
            ((key, item) for key, item in records.items()
             if key.startswith("admission-user-") and item.get("status") == "waiting"
             and float(item.get("expires_at", 0)) > now),
            key=lambda pair: (float(pair[1].get("joined_at", 0)), int(pair[1].get("user_id", 0))),
        )
        for _, waiter in waiters[:max(0, max_users - len(active))]:
            waiter.update(status="active", admitted_at=now)
            active.append(waiter)
        return len(active)

    def admission_status(self, presence_id: str, user_id: int,
                         max_users: int = 5, ttl: int = 45) -> dict:
        user_id = int(user_id)
        now = time.time()
        record_id = f"admission-user-{user_id}"
        with _PRESENCE_LOCK:
            records = self._load("web_presence")
            for key in list(records):
                if (key.startswith("admission-user-")
                        and float(records[key].get("expires_at", 0)) <= now):
                    del records[key]
            record = records.get(record_id)
            if record:
                sessions = dict(record.get("sessions") or {})
                if not sessions and record.get("presence_id") and float(record.get("expires_at", 0)) > now:
                    sessions[record["presence_id"]] = float(record["expires_at"])
                sessions = {key: expiry for key, expiry in sessions.items() if float(expiry) > now}
                sessions[presence_id] = now + ttl
                record.update(presence_id=presence_id, sessions=sessions,
                              expires_at=max(sessions.values()), last_seen=now)
            else:
                record = {"user_id": user_id, "presence_id": presence_id,
                          "sessions": {presence_id: now + ttl},
                          "status": "waiting", "joined_at": now,
                          "last_seen": now, "expires_at": now + ttl}
                records[record_id] = record
            active = self._promote_admission_waiters_locked(records, now, max_users)
            waiters = sorted(
                ((key, item) for key, item in records.items()
                 if key.startswith("admission-user-") and item.get("status") == "waiting"
                 and float(item.get("expires_at", 0)) > now),
                key=lambda pair: (float(pair[1].get("joined_at", 0)), int(pair[1].get("user_id", 0))),
            )
            position = next((index for index, (key, _) in enumerate(waiters, 1)
                             if key == record_id), 0)
            self._u("web_presence", records)
            return {"admitted": record.get("status") == "active", "active": active,
                    "limit": max_users, "waiting": len(waiters), "position": position}

    def release_admission_presence(self, presence_id: str, max_users: int = 5,
                                   user_id: int | None = None) -> None:
        now = time.time()
        with _PRESENCE_LOCK:
            records = self._load("web_presence")
            for key in list(records):
                if not key.startswith("admission-user-"):
                    continue
                record = records[key]
                if user_id is not None and int(record.get("user_id", 0)) != int(user_id):
                    continue
                if float(record.get("expires_at", 0)) <= now:
                    del records[key]
                    continue
                sessions = dict(record.get("sessions") or {})
                if not sessions and record.get("presence_id"):
                    sessions[record["presence_id"]] = float(record.get("expires_at", 0))
                sessions.pop(presence_id, None)
                sessions = {session: expiry for session, expiry in sessions.items()
                            if float(expiry) > now}
                if sessions:
                    record.update(sessions=sessions, presence_id=next(iter(sessions)),
                                  expires_at=max(sessions.values()))
                else:
                    del records[key]
            self._promote_admission_waiters_locked(records, now, max_users)
            self._u("web_presence", records)

    def claim_presence(self, presence_id: str, user_id: int, max_users: int = 8, ttl: int = 45) -> bool:
        now = time.time()
        with _PRESENCE_LOCK:
            slots = self._load("web_presence")
            if self.touch_presence(presence_id, ttl):
                return True
            for index in range(max_users):
                key = f"slot-{index}"
                slot = slots.get(key, {})
                if (slot.get("presence_id") == presence_id or
                        not slot.get("active") or float(slot.get("expires_at", 0)) < now):
                    slots[key] = {"active": True, "presence_id": presence_id,
                                  "user_id": int(user_id), "expires_at": now + ttl}
                    self._u("web_presence", slots)
                    return True
            return False

    def touch_presence(self, presence_id: str, ttl: int = 45) -> bool:
        with _PRESENCE_LOCK:
            slots = self._load("web_presence")
            for slot in slots.values():
                if slot.get("presence_id") == presence_id and slot.get("active") and float(slot.get("expires_at", 0)) >= time.time():
                    slot["expires_at"] = time.time() + ttl
                    self._u("web_presence", slots)
                    return True
        return False

    def release_presence(self, presence_id: str) -> None:
        with _PRESENCE_LOCK:
            slots = self._load("web_presence")
            for slot in slots.values():
                if slot.get("presence_id") == presence_id:
                    slot.update({"active": False, "expires_at": 0})
            self._u("web_presence", slots)

    def active_presence_count(self) -> int:
        now = time.time()
        with _PRESENCE_LOCK:
            return sum(1 for slot in self._load("web_presence").values()
                       if slot.get("active") and float(slot.get("expires_at", 0)) >= now)

    def transfer_coins(self, from_id, to_id, amount, from_name="", to_name="") -> dict:
        if amount <= 0:
            return {"ok": False, "error": "Amount must be positive"}
        if from_id == to_id:
            return {"ok": False, "error": "Cannot transfer to yourself"}
        if self.get_balance(from_id) < amount:
            return {"ok": False, "error": "Insufficient balance"}
        if not self.get_user(to_id):
            return {"ok": False, "error": "Recipient not found"}
        self.add_coins(from_id, -amount)
        self.add_coins(to_id,    amount)
        self.log_transaction("transfer", from_id, to_id, amount,
                             {"from_name": from_name, "to_name": to_name})
        return {"ok": True, "new_balance": self.get_balance(from_id)}

    def log_transaction(self, tx_type, from_id, to_id, amount, details=None):
        txs = self._load("transactions")
        tid = uuid.uuid4().hex
        txs[tid] = {"id": tid, "type": tx_type, "from_id": from_id, "to_id": to_id,
                    "amount": amount, "details": details or {}, "ts": time.time()}
        if tx_type == "auction_sale":
            wins = sorted((row for row in txs.values()
                           if row.get("type") == "auction_sale" and row.get("from_id") == from_id),
                          key=lambda row: row.get("ts", 0), reverse=True)
            for row in wins[10:]:
                txs.pop(row["id"], None)
        self._u("transactions", txs)

    def get_transactions(self, user_id: int, limit=10) -> list:
        txs = self._load("transactions")
        items = [v for v in txs.values()
                 if v.get("from_id") == user_id or v.get("to_id") == user_id]
        items.sort(key=lambda x: x.get("ts", 0), reverse=True)
        return items[:limit]

    def increment_listing_views(self, listing_id: str):
        market = self._load("market")
        if listing_id in market:
            market[listing_id]["views"] = market[listing_id].get("views", 0) + 1
            self._u("market", market)

    def record_visit(self, ip: str):
        import datetime
        stats = self._load("stats")
        today = datetime.date.today().strftime("%Y-%m-%d")
        day   = stats.setdefault(today, {})
        if ip not in day:
            day[ip] = time.time()
            self._u("stats", stats)

    def get_daily_visits(self, days: int = 7) -> list:
        import datetime
        stats  = self._load("stats")
        result = []
        for i in range(days - 1, -1, -1):
            d = (datetime.date.today() - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
            result.append({"date": d, "count": len(stats.get(d, {}))})
        return result

    def verify_api_key(self, key: str) -> bool:
        settings = self._load("settings")
        keys     = settings.get("web_api_keys", {}).get("keys", [])
        return any(k["key"] == key for k in keys)

    def get_profile(self, user_id: int):
        return {k: v for k, v in (self.get_user(user_id) or {}).items()
                if k not in {"characters", "favorites"}}

    def get_public_media(self):
        settings = self._load("settings")
        clean = _media_metadata
        return {"logo": clean(settings.get("site_logo")), "ad": clean(settings.get("ad_banner")),
                "slides": [clean(slide) for slide in settings.get("welcome_slides", [])]}

    def get_logo(self, include_data=True) -> dict | None:
        logo = self._load("settings").get("site_logo")
        return logo if logo and logo.get("data") else None

    @invalidate_display
    def set_logo(self, data_b64: str, mime: str) -> None:
        s = self._load("settings")
        s["site_logo"] = {"data": data_b64, "mime": mime, "version": hashlib.sha256(data_b64.encode()).hexdigest()}
        self._u("settings", s)

    @invalidate_display
    def delete_logo(self) -> None:
        s = self._load("settings")
        s.pop("site_logo", None)
        self._u("settings", s)

    def get_welcome_slide(self, index):
        return self.get_welcome_slides()[index]

    def get_welcome_slides(self, include_data=True) -> list:
        return self._load("settings").get("welcome_slides", [])

    @invalidate_display
    def set_welcome_slides(self, slides: list) -> None:
        slides = [dict(slide, version=hashlib.sha256(slide["data"].encode()).hexdigest()) for slide in slides]
        s = self._load("settings")
        s["welcome_slides"] = slides
        self._u("settings", s)

    @invalidate_display
    def delete_welcome_slide(self, index: int) -> None:
        slides = self.get_welcome_slides()
        if 0 <= index < len(slides):
            slides.pop(index)
            self.set_welcome_slides(slides)

    def get_lucky_pool(self) -> int:
        return int(self._load("settings").get("lucky_pool", {}).get("coins", 0))
    def add_lucky_pool(self, amount: int) -> int:
        settings = self._load("settings")
        pool = settings.setdefault("lucky_pool", {"coins": 0})
        pool["coins"] = int(pool.get("coins", 0)) + int(amount)
        self._u("settings", settings)
        return int(pool["coins"])
    def withdraw_lucky_pool(self, amount: int) -> bool:
        settings = self._load("settings")
        pool = settings.setdefault("lucky_pool", {"coins": 0})
        if int(pool.get("coins", 0)) < int(amount):
            return False
        pool["coins"] = int(pool.get("coins", 0)) - int(amount)
        self._u("settings", settings)
        return True

    def get_ad_banner(self, include_data=True) -> dict | None:
        ad = self._load("settings").get("ad_banner")
        return ad if ad and ad.get("data") else None

    @invalidate_display
    def set_ad_banner(self, data_b64: str, mime: str) -> None:
        s = self._load("settings")
        s["ad_banner"] = {"data": data_b64, "mime": mime, "version": hashlib.sha256(data_b64.encode()).hexdigest()}
        self._u("settings", s)

    @invalidate_display
    def delete_ad_banner(self) -> None:
        s = self._load("settings")
        s.pop("ad_banner", None)
        self._u("settings", s)

    def all_listings(self) -> list:
        return self._all_listings()

    def get_wheel_prizes(self) -> list:
        return self._load("wheel_config").get("prizes", [])

    def save_wheel_prizes(self, prizes: list) -> None:
        cfg = self._load("wheel_config")
        cfg["prizes"] = prizes
        self._u("wheel_config", cfg)

    def get_wheel_show(self) -> bool:
        return bool(self._load("wheel_config").get("show", False))

    @invalidate_display
    def set_wheel_show(self, show: bool) -> None:
        cfg = self._load("wheel_config")
        cfg["show"] = bool(show)
        self._u("wheel_config", cfg)

    def get_card_update_show(self) -> bool:
        return bool(self._load("card_update_config").get("show", False))

    @invalidate_display
    def set_card_update_show(self, show: bool) -> None:
        cfg = self._load("card_update_config")
        cfg["show"] = bool(show)
        self._u("card_update_config", cfg)

    def get_card_update_usage(self, user_id: int) -> dict:
        with _PRESENCE_LOCK:
            today = _today_key()
            month = _month_key()
            users = self._load("card_update_usage")
            key = str(user_id)
            entry = users.get(key) or {}
            if entry.get("date") != today or entry.get("month") != month:
                entry = {"date": today, "month": month, "daily_used": 0, "monthly_used": 0}
                users[key] = entry
                self._u("card_update_usage", users)
            return {"date": today, "month": month,
                    "daily_used": int(entry.get("daily_used", 0)),
                    "monthly_used": int(entry.get("monthly_used", 0)),
                    "daily_limit": CARD_UPDATE_DAILY_LIMIT,
                    "monthly_limit": CARD_UPDATE_MONTHLY_LIMIT}

    def consume_card_update(self, user_id: int) -> tuple[bool, dict]:
        with _PRESENCE_LOCK:
            status = self.get_card_update_usage(user_id)
            if status["daily_used"] >= CARD_UPDATE_DAILY_LIMIT or status["monthly_used"] >= CARD_UPDATE_MONTHLY_LIMIT:
                return False, status
            users = self._load("card_update_usage")
            entry = users.setdefault(str(user_id), {"date": status["date"], "month": status["month"], "daily_used": 0, "monthly_used": 0})
            entry["daily_used"] = int(entry.get("daily_used", 0)) + 1
            entry["monthly_used"] = int(entry.get("monthly_used", 0)) + 1
            self._u("card_update_usage", users)
            return True, self.get_card_update_usage(user_id)

    def refund_card_update(self, user_id: int) -> dict:
        with _PRESENCE_LOCK:
            status = self.get_card_update_usage(user_id)
            users = self._load("card_update_usage")
            entry = users.get(str(user_id))
            if entry and entry.get("date") == status["date"] and entry.get("month") == status["month"]:
                entry["daily_used"] = max(0, int(entry.get("daily_used", 0)) - 1)
                entry["monthly_used"] = max(0, int(entry.get("monthly_used", 0)) - 1)
                self._u("card_update_usage", users)
            return self.get_card_update_usage(user_id)

    def get_daily_rarity_quota(self) -> dict:
        with _PRESENCE_LOCK:
            today = _today_key()
            cfg = self._load("rarity_quota")
            limits = _clean_daily_rarity_limits(cfg.get("limits"))
            used = {rarity: max(0, int((cfg.get("used") or {}).get(rarity, 0))) for rarity in DAILY_RARITY_KEYS}
            if cfg.get("date") != today:
                used = {rarity: 0 for rarity in DAILY_RARITY_KEYS}
                cfg = {"date": today, "limits": limits, "used": used}
                self._u("rarity_quota", cfg)
            return {"date": today, "limits": limits, "used": used}

    def set_daily_rarity_limits(self, limits: dict) -> dict:
        with _PRESENCE_LOCK:
            today = _today_key()
            cfg = self._load("rarity_quota")
            used = {rarity: max(0, int((cfg.get("used") or {}).get(rarity, 0))) for rarity in DAILY_RARITY_KEYS}
            if cfg.get("date") != today:
                used = {rarity: 0 for rarity in DAILY_RARITY_KEYS}
            clean = _clean_daily_rarity_limits(limits)
            self._u("rarity_quota", {"date": today, "limits": clean, "used": used})
            return {"date": today, "limits": clean, "used": used}

    def claim_daily_rarity(self, rarity: str) -> bool:
        if rarity not in DAILY_RARITY_KEYS:
            return False
        with _PRESENCE_LOCK:
            status = self.get_daily_rarity_quota()
            limit = status["limits"].get(rarity, 0)
            if limit == DAILY_RARITY_UNLIMITED:
                return True
            if limit <= 0 or status["used"].get(rarity, 0) >= limit:
                return False
            cfg = self._load("rarity_quota")
            used = cfg.setdefault("used", {})
            used[rarity] = int(used.get(rarity, 0)) + 1
            self._u("rarity_quota", cfg)
            return True

    def release_daily_rarity(self, rarity: str) -> None:
        """Refund one previously claimed finite rarity quota slot."""
        if rarity not in DAILY_RARITY_KEYS:
            return
        with _PRESENCE_LOCK:
            status = self.get_daily_rarity_quota()
            if status["limits"].get(rarity, 0) == DAILY_RARITY_UNLIMITED:
                return
            cfg = self._load("rarity_quota")
            used = cfg.setdefault("used", {})
            if int(used.get(rarity, 0)) <= 0:
                return
            used[rarity] = int(used[rarity]) - 1
            self._u("rarity_quota", cfg)

    def get_rocket_show(self) -> bool:
        return bool(self._load("rocket_config").get("show", False))
    @invalidate_display
    def set_rocket_show(self, show: bool) -> None:
        cfg = self._load("rocket_config"); cfg["show"] = bool(show); self._u("rocket_config", cfg)
    def get_rocket_pool(self) -> int:
        return int(self._load("rocket_config").get("pool", 0))
    def add_rocket_pool(self, amount: int) -> int:
        cfg = self._load("rocket_config"); cfg["pool"] = int(cfg.get("pool", 0)) + int(amount); self._u("rocket_config", cfg); return cfg["pool"]
    def withdraw_rocket_pool(self, amount: int) -> bool:
        cfg = self._load("rocket_config")
        if int(cfg.get("pool", 0)) < int(amount): return False
        cfg["pool"] -= int(amount); self._u("rocket_config", cfg); return True
    def get_rocket_state(self) -> dict:
        return self._load("rocket_round")
    def set_rocket_state(self, state: dict) -> None:
        self._u("rocket_round", state)
    def place_rocket_bet(self, user_id: int, amount: int, round_id: str) -> dict:
        """Apply a synthetic Rocket bet under the local store's process lock."""
        user_id, amount, uid = int(user_id), int(amount), str(int(user_id))
        if amount <= 0:
            return {"ok": False, "error": "Enter a valid bet amount", "status": 400}
        with _PRESENCE_LOCK:
            state = self._load("rocket_round")
            if not round_id or state.get("round_id") != round_id:
                return {"ok": False, "error": "Round changed. Please try again.", "status": 409}
            if state.get("phase") not in ("WAITING", "BETTING_OPEN"):
                return {"ok": False, "error": "Betting is closed", "status": 409}
            if (state.get("bets") or {}).get(uid):
                return {"ok": False, "error": "You already placed a bet", "status": 409}
            users = self._load("users")
            user = users.get(uid)
            if not user or int(user.get("coins", 0)) < amount:
                return {"ok": False, "error": "Insufficient balance", "status": 400}

            names = ("users", "rocket_config", "rocket_round")
            before = {name: deepcopy(self._load(name)) for name in names}
            try:
                user["coins"] = int(user.get("coins", 0)) - amount
                config = self._load("rocket_config")
                config["pool"] = int(config.get("pool", 0)) + amount
                bet = {"amount": amount, "status": "ACTIVE"}
                state.setdefault("bets", {})[uid] = bet
                self._u("users", users)
                self._u("rocket_config", config)
                self._u("rocket_round", state)
            except Exception:
                # Local JSON storage is for development/tests, but still restore
                # all three documents if any part of this synthetic commit fails.
                for name, document in before.items():
                    self._cache[name] = document
                for name in names:
                    try:
                        self._save(name)
                    except Exception:
                        pass
                raise
            return {"ok": True, "bet": bet}

    def pay_rocket_cashout(self, user_id, state, multiplier):
        # The local JSON backend is development-only; production uses Mongo transactions.
        bet = state["bets"][str(user_id)]
        payout = int(round(int(bet["amount"]) * multiplier))
        if not self.withdraw_rocket_pool(payout):
            return None
        self.add_coins(user_id, payout)
        bet.update(status="CASHED_OUT", multiplier=multiplier, payout=payout)
        self.set_rocket_state(state)
        return bet

    def get_redeem_codes(self) -> list:
        return list(self._load("wheel_codes").values())

    def add_redeem_code(self, code: str, limit: int) -> str:
        codes = self._load("wheel_codes")
        cid   = uuid.uuid4().hex
        codes[cid] = {
            "id": cid, "code": code.upper().strip(),
            "limit": int(limit), "uses": 0, "created_at": time.time(),
        }
        self._u("wheel_codes", codes)
        return cid

    def delete_redeem_code(self, code_id: str) -> None:
        codes = self._load("wheel_codes")
        codes.pop(code_id, None)
        self._u("wheel_codes", codes)

    def use_redeem_code(self, code_text: str, user_id: int) -> tuple:
        with _PRESENCE_LOCK:
            codes = self._load("wheel_codes")
            doc = next((v for v in codes.values()
                        if v.get("code") == code_text.upper().strip()), None)
            if not doc:
                return None, "Invalid secret code"
            uid = str(int(user_id))
            if uid in doc.get("used_by", []):
                return None, "You already used this code"
            lim, uses = doc.get("limit", 0), doc.get("uses", 0)
            if lim > 0 and uses >= lim:
                return None, "This code has reached its usage limit"
            doc["uses"] = uses + 1
            doc.setdefault("used_by", []).append(uid)
            self._u("wheel_codes", codes)
            return doc, None

    def get_char_by_id(self, char_id: str):
        """Resolve a card from local master data or any cached user harem."""
        target = str(char_id).strip()
        chars = self._load("characters")
        values = chars.values() if isinstance(chars, dict) else chars
        for value in values:
            if str(value.get("id")) == target:
                return dict(value)
        for user in self._load("users").values():
            for value in user.get("characters", []):
                if str(value.get("id")) == target:
                    return dict(value)
        return None

    def get_chars_by_rarity(self, rarity: str) -> list:
        label = str(rarity or "").strip().split()[-1].lower()
        if label == "legendary": label = "legend"
        values = self._load("characters")
        source = list(values.values()) if isinstance(values, dict) else list(values or [])
        result = [dict(value) for value in source if str(value.get("rarity", "")).strip().split()[-1].lower() in {label, "legendary" if label == "legend" else label}]
        if result:
            return result
        for user in self._load("users").values():
            for value in user.get("characters", []):
                current = str(value.get("rarity", "")).strip().split()[-1].lower()
                if current == label or (label == "legend" and current == "legendary"):
                    result.append(dict(value))
        return result

    def get_event_draw_characters(self, rarities, card_ids) -> list:
        rarity_keys = {_rarity_tail(item) for item in (rarities or [])}
        rarity_keys.discard("")
        wanted_ids = {str(item).strip() for item in (card_ids or []) if str(item).strip()}
        master = self._load("characters")
        source = list(master.values()) if isinstance(master, dict) else list(master or [])
        matches = [dict(item) for item in source
                   if str(item.get("id", "")).strip() in wanted_ids
                   or _rarity_tail(item.get("rarity")) in rarity_keys]
        found_ids = {str(item.get("id", "")).strip() for item in source}
        missing_ids = wanted_ids - found_ids
        missing_rarities = {key for key in rarity_keys
                            if not any(_rarity_tail(item.get("rarity")) == key for item in source)}
        if missing_ids or missing_rarities:
            users = self._load("users")
            fallback = [item for user in users.values() for item in user.get("characters", [])
                        if (str(item.get("id", "")).strip() in missing_ids
                            or _rarity_tail(item.get("rarity")) in missing_rarities)]
            seen = {(str(item.get("id", "")).strip(), _rarity_tail(item.get("rarity"))) for item in matches}
            for item in fallback:
                marker = (str(item.get("id", "")).strip(), _rarity_tail(item.get("rarity")))
                if marker not in seen:
                    matches.append(dict(item))
                    seen.add(marker)
        return matches

    def top_users(self, limit=50) -> list:
        items = list(self._load("users").values())
        items.sort(key=lambda x: x.get("coins", 0), reverse=True)
        return items[:limit]


# ── factory ───────────────────────────────────────────────────────────────────

_db: MongoWebDB | LocalWebDB | None = None
_DB_LOCK = RLock()


def reset_db() -> None:
    """Force the next get_db() call to create a fresh connection."""
    global _db
    _db = None


def get_db() -> MongoWebDB | LocalWebDB:
    with _DB_LOCK:
        return _get_db()


def _get_db() -> MongoWebDB | LocalWebDB:
    global _db
    if _db is None:
        try:
            from web.config_store import get as _cfg
        except ModuleNotFoundError:
            from config_store import get as _cfg  # type: ignore
        mongo_uri = _cfg("MONGO_URI")
        db_name   = _cfg("DB_NAME", "waifu_bot")
        if mongo_uri:
            # A configured database is authoritative; never lose writes into a
            # disposable JSON fallback when MongoDB is unavailable.
            _db = MongoWebDB(mongo_uri, db_name)
        else:
            if os.environ.get("VERCEL") == "1":
                raise RuntimeError("MONGO_URI is required on Vercel.")
            print("[WebDB] No MONGO_URI — using local JSON store")
            _db = LocalWebDB()
    return _db
