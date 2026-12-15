"""
web/app.py — Waifu Market standalone web application.
Run: python web/app.py  (or python -m web.app)
"""
from __future__ import annotations
import base64
import hashlib
import hmac
import io
import json
import math
import os
import time
import random
import re
import secrets
import tempfile
import subprocess
import urllib.parse
import uuid
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, time as datetime_time, timezone
from PIL import Image, ImageOps
from functools import lru_cache, wraps
from threading import Lock
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

try:
    from bson import ObjectId
    from bson.json_util import default as _bson_json_default
except ImportError:  # The local JSON store can run without PyMongo.
    ObjectId = None
    _bson_json_default = None

try:
    from pymongo.errors import PyMongoError
except ImportError:  # Allow local JSON-only installs without the optional Mongo driver.
    class PyMongoError(Exception):
        pass

import requests as _req
from flask import (Flask, render_template, request, session, redirect,
                   url_for, jsonify, send_file, abort, g)

try:
    from web.db          import get_db, reset_db, usd, RARITY_VALUE, DAILY_RARITY_KEYS, DAILY_RARITY_UNLIMITED, _ago, LIST_FEE
    from web.auth        import verify_telegram_login, verify_webapp_data, valid_user_id, set_bot_token, login_required, api_login_required
    from web.config_store import get as _cfg, get_int as _cfg_int, save as _cfg_save, \
                                  reload as _cfg_reload, is_configured, all_config
except ModuleNotFoundError:
    from db          import get_db, reset_db, usd, RARITY_VALUE, DAILY_RARITY_KEYS, DAILY_RARITY_UNLIMITED, _ago, LIST_FEE  # type: ignore
    from auth        import verify_telegram_login, verify_webapp_data, valid_user_id, set_bot_token, login_required, api_login_required  # type: ignore
    from config_store import get as _cfg, get_int as _cfg_int, save as _cfg_save, \
                                  reload as _cfg_reload, is_configured, all_config  # type: ignore

IS_VERCEL = os.environ.get("VERCEL") == "1"
if IS_VERCEL:
    required = ("MONGO_URI", "BOT_TOKEN", "BOT_USERNAME", "OWNER_ID", "SESSION_SECRET")
    missing = [key for key in required if not os.environ.get(key, "").strip()]
    if missing:
        raise RuntimeError("Set Vercel environment variables: " + ", ".join(missing))
    if len(os.environ["SESSION_SECRET"].strip()) < 32:
        raise RuntimeError("SESSION_SECRET must contain at least 32 random characters.")
    if not valid_user_id(os.environ["OWNER_ID"]):
        raise RuntimeError("OWNER_ID must be a positive Telegram user ID.")

try:
    from web.cleaning import clean_price
    from web.display_cache import display_state
except ModuleNotFoundError:
    from cleaning import clean_price
    from display_cache import display_state

try:
    from web import pvp as pvp_game
except ModuleNotFoundError:
    import pvp as pvp_game

try:
    from web.video_media import transcode_480p, extract_video_poster, MAX_VIDEO_INPUT
except ModuleNotFoundError:
    from video_media import transcode_480p, extract_video_poster, MAX_VIDEO_INPUT

app = Flask(__name__, template_folder="templates", static_folder="static")
if IS_VERCEL or os.environ.get("TRUST_PROXY") == "1":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

# Keep CSS/JS/images in the browser cache so repeated page switches do not
# redownload the same assets. The moderate TTL avoids stale deploys.
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 3600
app.secret_key = os.environ.get("SESSION_SECRET", os.urandom(32))
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_REFRESH_EACH_REQUEST=False,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_VERCEL or os.environ.get("SESSION_COOKIE_SECURE", "0") == "1",
    MAX_CONTENT_LENGTH=(4 * 1024 * 1024 + 64 * 1024) if IS_VERCEL else 32 * 1024 * 1024,
)
app.permanent_session_lifetime = 60 * 60 * 24 * 30
ROBOT_VERIFICATION_TTL_SECONDS = 24 * 60 * 60
# Card Update odds are stored as probabilities because the spin endpoint
# compares them directly with random.random(). The labels below use the
# canonical rarity names used by the database and bot.
UNIVERSAL_RARITY = "⛩️ Universal"
CARD_UPDATE_CHANCES = {
    "🟡 Legend": {
        "💮 Mythical": 0.45,
        "⚜️ Divine": 0.35,
        "✨ Cataphract": 0.10,
        "⚡️ CrossVerse": 0.04,
        "🪞 Supreme": 0.02,
        "🌸 Special Edition": 0.01,
        UNIVERSAL_RARITY: 0.00001,  # 0.001%
    },
    "💮 Mythical": {
        "⚜️ Divine": 0.40,
        "✨ Cataphract": 0.30,
        "⚡️ CrossVerse": 0.15,
        "🪞 Supreme": 0.08,
        "🌸 Special Edition": 0.03,
        UNIVERSAL_RARITY: 0.00001,  # 0.001%
    },
    "⚜️ Divine": {
        "✨ Cataphract": 0.35,
        "⚡️ CrossVerse": 0.30,
        "🪞 Supreme": 0.20,
        "🌸 Special Edition": 0.10,
        UNIVERSAL_RARITY: 0.00001,  # 0.001%
    },
    "✨ Cataphract": {
        "⚡️ CrossVerse": 0.40,
        "🪞 Supreme": 0.30,
        "🌸 Special Edition": 0.20,
        UNIVERSAL_RARITY: 0.00001,  # 0.001%
    },
    "⚡️ CrossVerse": {
        "🪞 Supreme": 0.40,
        "🌸 Special Edition": 0.30,
        UNIVERSAL_RARITY: 0.0003,  # 0.03%
    },
    "🪞 Supreme": {
        "🌸 Special Edition": 0.35,
        UNIVERSAL_RARITY: 0.001,  # 0.1%
    },
    "🌸 Special Edition": {
        UNIVERSAL_RARITY: 0.015,  # 1.5%
    },
}

# Seller-entered auction starting price ranges, in cents. Bid amounts have no rarity ceiling.
AUCTION_MIN_PRICE = {
    "⛩️ Universal": 1500000,
    "🌸 Special Edition": 600000,
    "🪞 Supreme": 200000,
    "✨ Cataphract": 105000,
    "⚡️ CrossVerse": 60000,
    "⚜️ Divine": 15000,
    "💮 Mythical": 5000,
    "🟡 Legend": 3500,
    "🟤 Medium": 2500,
    "🔵 Rare": 1250,
    "⚪ Common": 750,
}

AUCTION_MAX_PRICE = {
    "⛩️ Universal": 2000000,
    "🌸 Special Edition": 1000000,
    "🪞 Supreme": 330000,
    "✨ Cataphract": 170000,
    "⚡️ CrossVerse": 90000,
    "⚜️ Divine": 23000,
    "💮 Mythical": 7500,
}


def is_auctionable(rarity):
    # Common, Rare, Medium and Legend are collection-only on the web.
    return RARITY_VALUE.get(rarity, 0) > RARITY_VALUE["🟡 Legend"]


@lru_cache(maxsize=128)
def _asset_version(path, modified, size):
    with open(path, "rb") as asset:
        return hashlib.sha256(asset.read()).hexdigest()[:16]


@app.url_defaults
def version_static_assets(endpoint, values):
    if endpoint == "static" and "filename" in values:
        path = os.path.join(app.static_folder, values["filename"])
        try:
            stat = os.stat(path)
            values.setdefault("v", _asset_version(path, stat.st_mtime_ns, stat.st_size))
        except OSError:
            pass


# ── dynamic config helpers (read fresh on every call) ─────────────────────────

def _bot_token()    -> str:  return _cfg("BOT_TOKEN")
def _bot_username() -> str:  return _cfg("BOT_USERNAME").lstrip("@")
def _owner_id()     -> int:  return _cfg_int("OWNER_ID")
def _bot_api_url()  -> str:  return _cfg("BOT_API_URL").rstrip("/")
def _bot_api_key()  -> str:  return _cfg("BOT_API_KEY")

def _refresh_auth():
    """Re-initialise the Telegram login verifier whenever BOT_TOKEN changes."""
    set_bot_token(_bot_token())

_refresh_auth()

# Maintenance is an explicit owner setting; cold starts never change it.


# ── helpers ───────────────────────────────────────────────────────────────────

def _nonnegative_int(value, default=0):
    try:
        return max(0, int(value))
    except (ValueError, TypeError, OverflowError):
        return default


def current_user() -> dict | None:
    if "user_id" not in session:
        return None
    return {
        "id":         session["user_id"],
        "first_name": session.get("first_name", ""),
        "username":   session.get("username",   ""),
        "photo_url":  session.get("photo_url",  ""),
        "level":      session.get("level", 1),
        "xp":         session.get("xp", 0),
    }


def _safe_next_url(value: str | None, fallback: str = "/") -> str:
    if not isinstance(value, (str, type(None))):
        return fallback
    value = (value or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value or any(ord(c) < 32 for c in value):
        return fallback
    # Old bot links and saved login destinations must not land on removed pages.
    path = urllib.parse.unquote(urllib.parse.urlsplit(value).path).rstrip("/")
    if path in {"/market", "/auction", "/harem", "/wallet"}:
        return fallback
    return value


def _robot_verified() -> bool:
    try:
        verified_at = float(session.get("robot_verified_at", 0))
    except (TypeError, ValueError):
        return False
    return verified_at > 0 and (time.time() - verified_at) < ROBOT_VERIFICATION_TTL_SECONDS


def is_owner() -> bool:
    u  = current_user()
    oid = _owner_id()
    if not u or not oid:
        return False
    # Telegram IDs are numeric, but older signed session cookies can contain
    # the same ID as a string. Normalize both sides before comparing so the
    # owner is not incorrectly denied access to /admin.
    try:
        return int(u.get("id", 0)) == int(oid)
    except (TypeError, ValueError):
        return str(u.get("id", "")).strip() == str(oid).strip()


def _pick_prize(prizes: list) -> tuple:
    if not prizes:
        return None, -1
    total = sum(float(p.get("percent", 0)) for p in prizes)
    if total <= 0:
        idx = random.randrange(len(prizes))
        return prizes[idx], idx
    r = random.uniform(0, total)
    cumulative = 0.0
    for i, p in enumerate(prizes):
        cumulative += float(p.get("percent", 0))
        if r < cumulative:
            return p, i
    return prizes[-1], len(prizes) - 1


def _check_api_key() -> bool:
    auth = request.headers.get("Authorization", "")
    key  = auth[7:].strip() if auth.startswith("Bearer ") else request.args.get("api_key", "")
    return bool(key and get_db().verify_api_key(key))


EVENT_RARITIES = ("⚪ Common", "🔵 Rare", "🟤 Medium", "🟡 Legend", "💮 Mythical")
EVENT_DEFAULT = {
    "enabled": False, "title": "Mythical Stars",
    "description": "Limited-time card draw event", "cost_1": 100, "cost_10": 900,
    "ends_at": "", "background_url": "", "music_url": "", "sfx_url": "",
    "rarity_weights": [{"rarity": rarity, "weight": weight} for rarity, weight in zip(EVENT_RARITIES, (50, 25, 15, 9, 1))],
    "money_rewards": [
        {"kind": "thanks", "amount": 0, "weight": 100},
        {"kind": "money", "amount": 50, "weight": 40},
        {"kind": "money", "amount": 100, "weight": 30},
        {"kind": "money", "amount": 200, "weight": 20},
        {"kind": "money", "amount": 500, "weight": 10},
    ],
    "event_cards": [],
}

MAX_EVENT_REDEEM_KEY_COST = 1_000_000
MAX_EVENT_CASH_REWARD_CENTS = 100_000
_LEGACY_EVENT_KEY_COSTS = {4: 6, 5: 8}


def _event_rarity_key(value):
    parts = str(value or "").strip().split()
    label = parts[-1].lower() if parts else ""
    return "legend" if label == "legendary" else label


def _normalize_event_key_cost(value, migrate_legacy=False):
    try:
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            return 6
        cost = int(value)
    except (TypeError, ValueError, OverflowError):
        return 6
    if migrate_legacy:
        cost = _LEGACY_EVENT_KEY_COSTS.get(cost, cost)
    return cost if 1 <= cost <= MAX_EVENT_REDEEM_KEY_COST else 6


def _event_config():
    try:
        raw = _cfg("EVENT_CONFIG", "")
        value = json.loads(raw) if raw else {}
        if not isinstance(value, dict):
            value = {}
        try: migrate_legacy_key_costs = int(value.get("event_key_cost_version", 1)) < 2
        except (TypeError, ValueError, OverflowError): migrate_legacy_key_costs = True
        config = {**EVENT_DEFAULT, **value}
        if "rarity_weights" not in value:
            config["rarity_weights"] = EVENT_DEFAULT["rarity_weights"]
        if "event_cards" not in value:
            config["event_cards"] = [{"id": c.get("id"), "weight": c.get("weight", 0), "event_card": True} for c in value.get("cards", []) if isinstance(c, dict) and c.get("id")]
        if not isinstance(config.get("event_cards"), list):
            config["event_cards"] = []
        config["event_cards"] = [
            {**item, "keys_required": _normalize_event_key_cost(item.get("keys_required", 6), migrate_legacy_key_costs)}
            for item in config["event_cards"] if isinstance(item, dict)
        ]
        config["event_key_cost_version"] = 2
        enabled = config.get("enabled")
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
        config["enabled"] = bool(enabled)
        return config
    except (TypeError, ValueError, json.JSONDecodeError):
        return dict(EVENT_DEFAULT)

def _event_public(config):
    result = dict(config)
    result.pop("event_key_cost_version", None)
    result["event_cards"] = []
    event_cards = config.get("event_cards", [])
    for item in event_cards if isinstance(event_cards, list) else []:
        if not isinstance(item, dict) or not str(item.get("id", "")).strip():
            continue
        card = dict(item)
        card["keys_required"] = _normalize_event_key_cost(card.get("keys_required", 6))
        result["event_cards"].append(card)
    result["cost_1_display"] = usd(max(0, int(config.get("cost_1", 0) or 0)))
    result["cost_10_display"] = usd(max(0, int(config.get("cost_10", 0) or 0)))
    result["background_url"] = url_for("event_media", kind="background") if _cfg("EVENT_BACKGROUND_B64") else str(config.get("background_url", ""))
    result["music_url"] = url_for("event_media", kind="music") if _cfg("EVENT_MUSIC_B64") else str(config.get("music_url", ""))
    result["sfx_url"] = url_for("event_media", kind="sfx") if _cfg("EVENT_SFX_B64") else str(config.get("sfx_url", ""))
    return result


def _event_key_id(config):
    identity = f"{config.get('title', 'event')}\0{config.get('ends_at', '')}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _event_redeem_cards(config, db, user_id):
    event_id = _event_key_id(config)
    configured = config.get("event_cards", [])
    configured = configured if isinstance(configured, list) else []
    unique = []
    seen = set()
    for item in configured:
        if not isinstance(item, dict): continue
        card_id = str(item.get("id", "")).strip()
        if not card_id or card_id in seen: continue
        seen.add(card_id)
        master = db.get_char_by_id(card_id)
        if not master: continue
        media = _format_char_media(master)
        image = media.get("char_img", "")
        video = media.get("char_video", "")
        unique.append({
            "id": card_id,
            "name": str(master.get("name") or "Event Card"),
            "rarity": str(master.get("rarity") or "Common"),
            "image_url": image if media.get("char_has_media") else "",
            "full_image_url": (media.get("char_img_full", image) or image) if media.get("char_has_media") else "",
            "video_url": video or "",
            "keys_required": _normalize_event_key_cost(item.get("keys_required", 6)),
        })
    state = db.get_event_state(user_id, event_id, [card["id"] for card in unique])
    claimed = set(state.get("claimed", []))
    for card in unique:
        card["claimed"] = card["id"] in claimed
    return {"event_keys": state["keys"], "cards": unique}


_tg_file_info_cache: dict[str, dict] = {}

def _tg_file_info(file_id: str) -> dict | None:
    """Resolve a Telegram file_id once and keep the result in process memory."""
    token = _bot_token()
    if not token:
        return None
    key = (hashlib.sha256(token.encode()).hexdigest(), file_id)
    cached = _tg_file_info_cache.get(key)
    if cached and cached["expires_at"] > time.monotonic():
        return cached
    try:
        r = _req.get(
            f"https://api.telegram.org/bot{token}/getFile",
            params={"file_id": file_id}, timeout=6,
        )
        d = r.json()
        if d.get("ok"):
            result = d["result"]
            info = {
                "url": f"https://api.telegram.org/file/bot{token}/{result['file_path']}",
                "path": result.get("file_path", ""),
                "expires_at": time.monotonic() + 3000,
            }
            if len(_tg_file_info_cache) >= 512:
                _tg_file_info_cache.pop(next(iter(_tg_file_info_cache)))
            _tg_file_info_cache[key] = info
            return info
    except Exception:
        pass
    return None


def _media_ref(value) -> str:
    """Accept the common bot media shapes and return one remote reference."""
    if isinstance(value, (list, tuple)):
        # Telegram photo sizes are normally ordered smallest → largest.
        return _media_ref(value[-1]) if value else ""
    if isinstance(value, dict):
        value = (
            value.get("file_id") or value.get("fileId") or value.get("url")
            or value.get("file_url") or value.get("path") or ""
        )
    return str(value or "").strip()


def _media_kind(value: str, hint: str = "") -> str:
    """Determine whether a bot media reference should render as image or video."""
    hint = str(hint or "").lower()
    if "video" in hint or "animation" in hint:
        return "video"
    ref = _media_ref(value).lower().split("?", 1)[0]
    # Do not call Telegram getFile while rendering a page. Explicit video
    # fields/media_type and normal file extensions are enough to classify most
    # records; the proxy resolves the file_id only when the media is requested.
    return "video" if ref.endswith((
        ".mp4", ".webm", ".mov", ".m4v", ".ogv", ".avi", ".mkv"
    )) else "image"


def _media_token(value: str) -> str:
    raw = _media_ref(value).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _media_from_token(token: str) -> str:
    return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")


def media_url(value, fallback: str | None = None, hint: str = "") -> str | None:
    """Return a same-origin cached URL; the browser never fetches bot media directly."""
    ref = _media_ref(value)
    if not ref:
        return fallback
    if hint == "poster":
        query = {"p": 1}
    elif hint == "full":
        query = {"w": 1600}
    elif _media_kind(ref, hint) == "video":
        query = {"q": "480"}
    else:
        query = {"w": 640}
    return url_for("media_proxy", token=_media_token(ref), **query)


def char_img_url(img_url: str) -> str:
    return media_url(img_url, url_for("static", filename="img/card-placeholder.svg")) or url_for(
        "static", filename="img/card-placeholder.svg"
    )


def _format_char_media(char: dict) -> dict:
    """Normalize image/video fields from bot character records for every page."""
    image_ref = next(
        (_media_ref(char.get(k)) for k in
         ("img_url", "image_url", "photo_url", "photo", "poto", "image", "img",
          "photo_file_id", "image_file_id", "file_id", "poster_url", "thumbnail_url",
          "thumb_url", "thumbnail", "thumb", "cover_url")
         if _media_ref(char.get(k))),
        "",
    )
    video_ref = next(
        (_media_ref(char.get(k)) for k in
         ("video_url", "vd_url", "vd", "video", "video_file_id", "animation",
          "animation_file_id")
         if _media_ref(char.get(k))),
        "",
    )
    image_is_video = image_ref and _media_kind(image_ref, str(char.get("media_type", ""))) == "video"
    if video_ref or image_is_video:
        video_ref = video_ref or image_ref
        poster_ref = image_ref if image_ref and image_ref != video_ref else ""
        if not poster_ref:
            poster_ref = next(
                (_media_ref(char.get(k)) for k in
                 ("poster_url", "thumbnail_url", "thumb_url", "thumbnail", "thumb", "cover_url")
                 if _media_ref(char.get(k)) and _media_ref(char.get(k)) != video_ref),
                "",
            )
        poster_url = media_url(poster_ref, None) if poster_ref else media_url(video_ref, None, hint="poster")
        return {
            "char_img": poster_url or url_for("static", filename="img/card-placeholder.svg"),
            "char_img_full": media_url(poster_ref, None, hint="full") if poster_ref else poster_url,
            "char_video": media_url(video_ref, None, hint="video"),
            "char_has_media": True,
        }
    return {
        "char_img": media_url(image_ref, url_for("static", filename="img/card-placeholder.svg")),
        "char_img_full": media_url(image_ref, url_for("static", filename="img/card-placeholder.svg"), hint="full"),
        "char_video": "",
        "char_has_media": bool(image_ref),
    }


def _resolve_user_name(db, user_id) -> str:
    if not user_id:
        return ""
    try:
        doc = db.get_user(int(user_id))
        if doc:
            name  = doc.get("first_name") or doc.get("username") or ""
            uname = doc.get("username", "")
            return f"{name} (@{uname})" if uname and name and name != uname else (name or uname or str(user_id))
    except Exception:
        pass
    return str(user_id)


@app.context_processor
def inject_site_logo():
    config = all_config()
    context = {
        "site_logo_url": None,
        "config": config,
        "ad_banner_url": config.get("AD_BANNER_URL", ""),
        "ad_banner_is_video": False,
        "is_owner": is_owner(),
        "rocket_show": False,
        "card_update_show": False,
        "clean_show": False,
        "lucky_buy_enabled": _cfg("LUCKY_BUY_ENABLED", "1") == "1",
    }
    try:
        state = display_state(get_db())
        logo = state["logo"]
        if logo:
            context["site_logo_url"] = url_for("site_logo", v=logo.get("version"))
        ad_banner = state["ad"]
        if ad_banner:
            context["ad_banner_url"] = url_for("ad_banner_media", v=ad_banner.get("version"))
            context["ad_banner_is_video"] = str(ad_banner.get("mime", "")).lower().startswith("video/")
            context["config"]["AD_BANNER_URL"] = context["ad_banner_url"]
        context.update({key: state[key] for key in ("rocket_show", "card_update_show", "wheel_show", "clean_show")})
    except Exception:
        pass
    return context


def _listing_datetime(value):
    """Interpret stored Unix seconds or Mongo dates as UTC for display."""
    try:
        if isinstance(value, datetime):
            return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        if isinstance(value, date):
            return datetime.combine(value, datetime_time.min, tzinfo=timezone.utc)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, tz=timezone.utc)
        if isinstance(value, str) and value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _listing_json_safe(value):
    """Copy listing values into JSON-safe forms without changing stored documents."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if ObjectId is not None and isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, dict):
        return {key: _listing_json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_listing_json_safe(item) for item in value]
    # Preserve native JSON values; other BSON types use Mongo's extended JSON.
    if value is None or type(value) in (str, int, float, bool):
        return value
    if _bson_json_default is not None:
        try:
            return _listing_json_safe(_bson_json_default(value))
        except (TypeError, ValueError):
            pass
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    return str(value)


def _fmt_listing(lst: dict) -> dict:
    lst = dict(lst)
    lst["_id_str"]   = str(lst.get("_id", lst.get("id", "")))
    lst["price_str"] = usd(lst.get("price", 0))
    lst["is_auction"] = lst.get("listing_type", "fixed") == "auction"
    bid = lst.get("highest_bid") or {}
    lst["bid_str"] = usd(bid.get("amount", 0)) if bid else "No bids"
    bidder_name = bid.get("bidder_name") or ""
    bidder_id = bid.get("bidder_id")
    lst["bidder_str"] = (f"{bidder_name} (ID: {bidder_id})" if bidder_name and bidder_id is not None
                         else str(bidder_name or bidder_id or "Unknown") if bid else "—")
    listed_at = _listing_datetime(lst.get("listed_at", 0))
    lst["ago"]       = _ago(listed_at.timestamp()) if listed_at else "Unknown"
    ends_at = _listing_datetime(lst.get("ends_at"))
    lst["ends_at_str"] = ends_at.strftime("%Y-%m-%d %H:%M UTC") if ends_at else "Not set"
    lst["is_expired"] = bool(ends_at and ends_at.timestamp() <= time.time())
    lst["views"]     = lst.get("views", 0)
    char = lst.get("char") or {}
    lst.update(_format_char_media(char))
    return lst


# ── before_request: show maintenance page if not configured ──────────────────

def _csrf_token():
    return session.setdefault("csrf_token", secrets.token_urlsafe(32))


app.jinja_env.globals["csrf_token"] = _csrf_token


def _banned_response():
    g.web_banned = True
    if request.path.startswith(('/api/', '/auth/')) and (request.is_json or request.path.startswith('/api/')):
        return jsonify(ok=False, banned=True, error="User Is Banned"), 403
    return render_template("banned.html"), 403


@app.before_request
def check_web_ban():
    if request.endpoint in {"static", "healthz", "media_proxy", "proxy_image", "site_logo", "welcome_media", "ad_banner_media"}:
        return
    uid = session.get("user_id")
    if uid and get_db().is_web_banned(uid):
        return _banned_response()


@app.before_request
def protect_requests():
    if request.is_json and request.method not in {"GET", "HEAD", "OPTIONS"}:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(ok=False, error="Expected a JSON object"), 400
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    if request.endpoint == "api_internal_rarity_gate":
        return  # This endpoint validates its own bot API key.
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return jsonify(ok=False, error="Cross-site request denied"), 403
    origin = request.headers.get("Origin")
    if origin:
        try:
            allowed_origin = urllib.parse.urlsplit(origin).netloc == request.host
        except ValueError:
            allowed_origin = False
        if not allowed_origin:
            return jsonify(ok=False, error="Cross-site request denied"), 403
    if request.endpoint == "webapp_auth":
        return  # Telegram HMAC authenticates the login payload.
    expected = session.get("csrf_token", "")
    submitted = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    if not expected or not hmac.compare_digest(expected.encode(), submitted.encode()):
        return jsonify(ok=False, error="Your session changed. Refresh the page and try again."), 403


@app.before_request
def prevent_duplicate_actions():
    protected = {'api_rocket_bet', 'api_rocket_cashout',
                 'api_card_update_spin', 'api_wheel_spin',
                 'api_event_claim', 'api_admin_delist', 'admin_reset_pool'}
    uid = session.get('user_id')
    if request.method in {'POST', 'DELETE'} and uid and request.endpoint in protected:
        token = get_db().begin_action(uid, request.endpoint)
        if not token:
            return jsonify(ok=False, error='Please wait before trying again.'), 429
        g.action_guard = (uid, request.endpoint, token)


def rocket_serialized(view):
    """Serialize shared round writes across Vercel instances, not just per user."""
    @wraps(view)
    def guarded(*args, **kwargs):
        if request.endpoint == 'admin_reset_pool' and (not is_owner() or (request.get_json(silent=True) or {}).get('pool') != 'rocket'):
            return view(*args, **kwargs)
        db = get_db()
        # Polls yield immediately; player actions get a brief chance to acquire the round.
        deadline = time.monotonic() + (0.75 if request.method == 'POST' else 0)
        token = db.begin_action(0, 'rocket_round')
        while not token and time.monotonic() < deadline:
            time.sleep(0.025)
            token = db.begin_action(0, 'rocket_round')
        if not token:
            return jsonify(ok=False, transient=True, error='Rocket is busy. Please try again.'), 503
        try:
            g.rocket_action_at = time.time()
            return view(*args, **kwargs)
        finally:
            db.finish_action(0, 'rocket_round', token)
    return guarded


@app.after_request
def release_action_guard(response):
    guard = getattr(g, 'action_guard', None)
    if guard:
        payload = response.get_json(silent=True) or {}
        cooldown = 0.8 if payload.get('ok') and request.endpoint not in {'api_card_update_spin', 'api_wheel_spin'} else 0
        get_db().finish_action(*guard, cooldown=cooldown)
    return response


@app.after_request
def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if getattr(g, "web_banned", False) or request.endpoint not in {"static", "media_proxy", "proxy_image", "site_logo", "welcome_media", "ad_banner_media", "healthz"}:
        response.headers["Cache-Control"] = "no-store"
    return response


@app.before_request
def _check_setup():
    exempt = {"setup", "static", "maintenance", "healthz", "bot_status",
              "proxy_image", "media_proxy", "site_logo", "welcome_media", "ad_banner_media", "capacity_status",
              "capacity_release", "bot_auth", "telegram_auth", "webapp_auth",
              "logout", "index", "verify_gate"}
    if request.endpoint is None or request.endpoint in exempt:
        return
    # The owner must still be able to enter the Mini App and open Admin while
    # the public site is being configured or temporarily maintained. This is
    # especially important for Telegram WebApp sessions, which authenticate
    # immediately before redirecting to the home page.
    owner_session = is_owner()
    if not is_configured() and not owner_session:
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error="The market is being configured. Please try again later."), 503
        return render_template("maintenance.html"), 503
    if _cfg("MAINTENANCE_MODE", "0") == "1" and not owner_session:
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error="The market is under maintenance. Please try again later."), 503
        return render_template("maintenance.html", maintenance_mode=True), 503
    # track unique daily visitors (skip bots/API calls)
    if request.method == "GET" and not request.path.startswith("/api/") and request.endpoint not in {"proxy_image", "site_logo", "bot_status", "api_bot_status"}:
        try:
            ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
            if ip:
                get_db().record_visit(ip)
        except Exception:
            pass


CAPACITY_LIMIT = 5
PRESENCE_TTL_SECONDS = 45


def _admission_state():
    presence_id = session.setdefault("presence_id", secrets.token_urlsafe(24))
    return get_db().admission_status(
        presence_id, int(session["user_id"]), CAPACITY_LIMIT, PRESENCE_TTL_SECONDS,
    )


@app.before_request
def enforce_mini_app_capacity():
    """Fail closed when full; the Telegram owner has a separate reserved seat."""
    if "user_id" not in session or is_owner():
        return
    exempt = {
        "static", "healthz", "setup", "media_proxy", "proxy_image", "site_logo",
        "welcome_media", "ad_banner_media", "event_media", "capacity_status",
        "capacity_release", "bot_auth", "telegram_auth", "webapp_auth", "logout",
    }
    if request.endpoint in exempt:
        return
    try:
        state = _admission_state()
    except Exception:
        app.logger.exception("Mini App admission check failed; denying access")
        state = {"admitted": False, "active": 0, "limit": CAPACITY_LIMIT,
                 "waiting": 0, "position": 0, "unavailable": True}
    if state.get("admitted"):
        return
    if request.path.startswith("/api/") or request.is_json:
        return jsonify(ok=False, admitted=False, error="Guess App Is Busy"), 423
    return render_template("capacity_wait.html", **state), 200


# ── image proxy (with disk cache) ─────────────────────────────────────────────

_MEDIA_CACHE_DIR = os.path.join(tempfile.gettempdir(), "waifu-media-cache") if IS_VERCEL else os.path.join(os.path.dirname(__file__), "data", "media_cache")
os.makedirs(_MEDIA_CACHE_DIR, exist_ok=True)
_MAX_MEDIA_BYTES = (4 if IS_VERCEL else 256) * 1024 * 1024
_MAX_MEDIA_CACHE_BYTES = (128 if IS_VERCEL else 1024) * 1024 * 1024

_NO_IMAGE_PATH = os.path.join(os.path.dirname(__file__), "static", "img", "card-placeholder.svg")

def _serve_no_image():
    resp = send_file(_NO_IMAGE_PATH, mimetype="image/svg+xml")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Vercel-CDN-Cache-Control"] = "no-store"
    return resp


def _remove_media_cache_entry(cache_file: str) -> None:
    for path in (cache_file, cache_file + ".ct"):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _trim_media_cache(incoming_bytes: int = 0, exclude: str = "") -> None:
    """Evict least-recently-used media until the cache fits its 1GB budget."""
    entries = []
    total = 0
    try:
        names = os.listdir(_MEDIA_CACHE_DIR)
    except OSError:
        return

    for name in names:
        if name.endswith(".ct") or ".tmp." in name:
            continue
        path = os.path.join(_MEDIA_CACHE_DIR, name)
        if not os.path.isfile(path):
            continue
        try:
            size = os.path.getsize(path)
            accessed = os.path.getatime(path)
        except OSError:
            continue
        entries.append((accessed, path, size))
        total += size

    # The incoming file is not part of entries yet. Remove oldest files first.
    for accessed, path, size in sorted(entries, key=lambda item: item[0]):
        if total + incoming_bytes <= _MAX_MEDIA_CACHE_BYTES:
            break
        if path == exclude:
            continue
        _remove_media_cache_entry(path)
        total -= size


_MEDIA_LOCKS = [Lock() for _ in range(32)]


def _media_response(path, content_type, stable):
    response = send_file(path, mimetype=content_type, conditional=True)
    response.headers["Cache-Control"] = ("public, max-age=2592000, immutable" if stable
                                         else "public, max-age=300, stale-while-revalidate=60")
    response.headers["Vercel-CDN-Cache-Control"] = "public, s-maxage=" + ("2592000" if stable else "300")
    return response


def _serve_cached_media(ref: str):
    """Bounded per-instance disk cache, plus browser/CDN caching across visits."""
    ref = _media_ref(ref)
    thumbnail_size = 1600 if request.args.get("w") == "1600" else 640 if request.args.get("w") == "640" else 0
    thumbnail = thumbnail_size > 0
    video = request.args.get("q") == "480"
    poster = request.args.get("p") == "1"
    variant = ("|video480-v1:" + ("webm" if request.args.get("format") == "webm" else "mp4") if video
               else "|videoposter-v1" if poster else f"|thumb{thumbnail_size}-v1" if thumbnail else "")
    key = hashlib.sha256((ref + variant).encode()).hexdigest()
    with _MEDIA_LOCKS[int(key[:2], 16) % len(_MEDIA_LOCKS)]:
        return _fetch_cached_media(ref, key, thumbnail, video, poster, thumbnail_size)


def _fetch_cached_media(ref, key, thumbnail, video=False, poster=False, thumbnail_size=640):
    stable = not ref.startswith(("http://", "https://"))
    cache_file = os.path.join(_MEDIA_CACHE_DIR, key)
    meta_file = cache_file + ".ct"
    if os.path.exists(cache_file) and os.path.exists(meta_file):
        try:
            # External image URLs may be edited in place; refresh them after 5m.
            if not stable and time.time() - os.path.getmtime(cache_file) > 300:
                raise ValueError("external media expired")
            with open(meta_file) as metadata:
                content_type = metadata.read().strip()
            stat = os.stat(cache_file)
            os.utime(cache_file, (time.time(), stat.st_mtime))
            return _media_response(cache_file, content_type, stable)
        except (OSError, ValueError):
            _remove_media_cache_entry(cache_file)

    info = _tg_file_info(ref) if stable else None
    url = (info or {}).get("url") if stable else ref
    if not url:
        if video: return jsonify(ok=False, error="Video unavailable"), 422
        return _serve_no_image()
    temporary = f"{cache_file}.tmp.{secrets.token_hex(12)}"
    response = None
    try:
        response = _req.get(url, stream=True, timeout=(4, 8) if video else (6, 20))
        if response.status_code != 200:
            raise ValueError("upstream media unavailable")
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if not content_type:
            content_type = "video/mp4" if _media_kind(ref, (info or {}).get("path", "")) == "video" else "image/jpeg"
        image_variant = thumbnail and content_type.startswith("image/")
        download_limit = MAX_VIDEO_INPUT if video or poster else (12 * 1024 * 1024 if IS_VERCEL and image_variant else _MAX_MEDIA_BYTES)
        total = 0
        download_started = time.monotonic()
        with open(temporary, "wb") as output:
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if video and time.monotonic() - download_started > 10:
                    raise ValueError("video download timeout")
                if total > download_limit:
                    raise ValueError("media download limit exceeded")
                output.write(chunk)
        if video:
            output_format = "webm" if request.args.get("format") == "webm" else "mp4"
            converted_video = temporary + "." + output_format
            transcode_480p(temporary, converted_video, output_format)
            os.replace(converted_video, temporary)
            total = os.path.getsize(temporary)
            content_type = "video/" + output_format
        elif poster and (content_type.startswith("video/") or _media_kind(ref, (info or {}).get("path", "")) == "video"):
            converted_poster = temporary + ".jpg"
            extract_video_poster(temporary, converted_poster)
            os.replace(converted_poster, temporary)
            total = os.path.getsize(temporary)
            content_type = "image/jpeg"
        elif image_variant:
            try:
                with Image.open(temporary) as original:
                    if original.width * original.height > 25_000_000:
                        raise ValueError("image dimensions too large")
                    # Preserve animated GIF/WebP media instead of freezing frame 1.
                    if not getattr(original, "is_animated", False):
                        picture = ImageOps.exif_transpose(original)
                        picture.thumbnail((thumbnail_size, thumbnail_size), Image.Resampling.LANCZOS)
                        converted = io.BytesIO()
                        picture.convert("RGBA" if "A" in picture.getbands() else "RGB").save(converted, format="WEBP", quality=82)
                        optimized = converted.getvalue()
                        with open(temporary, "wb") as output:
                            output.write(optimized)
                        total = len(optimized)
                        content_type = "image/webp"
            except (OSError, Image.DecompressionBombError) as error:
                raise ValueError("invalid thumbnail image") from error
        if total > _MAX_MEDIA_BYTES:
            raise ValueError("media response limit exceeded")
        _trim_media_cache(incoming_bytes=total, exclude=cache_file)
        os.replace(temporary, cache_file)
        with open(meta_file, "w") as metadata:
            metadata.write(content_type)
        return _media_response(cache_file, content_type, stable)
    except (OSError, ValueError, _req.RequestException, subprocess.SubprocessError):
        if video:
            response_error = jsonify(ok=False, error="Unable to prepare this video. Try again or upload an MP4 under 5 minutes / 32 MB.")
            response_error.status_code = 422
            response_error.headers["Cache-Control"] = "no-store"
            response_error.headers["Vercel-CDN-Cache-Control"] = "no-store"
            return response_error
        if poster:
            return _serve_no_image()
        return _serve_no_image()
    finally:
        if response is not None:
            response.close()
        try:
            os.remove(temporary)
        except FileNotFoundError:
            pass


@app.route("/media/<token>")
def media_proxy(token):
    try:
        ref = _media_from_token(token)
    except (ValueError, UnicodeDecodeError):
        return _serve_no_image()
    return _serve_cached_media(ref)


@app.route("/img/<path:file_id>")
def proxy_image(file_id):
    """Backward-compatible URL for older saved listings."""
    return _serve_cached_media(file_id)


# ── setup wizard ──────────────────────────────────────────────────────────────

@app.route("/setup", methods=["GET", "POST"])
def setup():
    configured = is_configured()
    if configured and not is_owner():
        return redirect(url_for("index"))

    error   = None
    success = None

    if request.method == "POST":
        fields = ["MONGO_URI", "BOT_TOKEN", "BOT_USERNAME",
                  "OWNER_ID", "DB_NAME", "BOT_API_URL", "BOT_API_KEY"]
        data = {k: request.form.get(k, "").strip() for k in fields}

        for key in ("MONGO_URI", "BOT_TOKEN", "BOT_API_KEY"):
            if not data[key] or data[key] == "set":
                data[key] = _cfg(key)
        setup_key = os.environ.get("SETUP_KEY", "")
        if not configured and (not setup_key or not secrets.compare_digest(request.form.get("setup_key", "").encode(), setup_key.encode())):
            error = "Enter the setup key configured by the site operator."
        elif not valid_user_id(data["OWNER_ID"]):
            error = "Owner ID must be a positive numeric Telegram ID."
        elif not data["MONGO_URI"] or not data["BOT_TOKEN"] or not data["OWNER_ID"]:
            error = "MONGO_URI, BOT_TOKEN and OWNER_ID are required."
        else:
            _cfg_save({k: v for k, v in data.items() if v})
            _cfg_reload()
            reset_db()
            _refresh_auth()
            return redirect(url_for("index"))

    return render_template(
        "setup.html",
        user=current_user(),
        config=all_config(),
        bot_token_set=bool(_cfg("BOT_TOKEN")),
        mongo_set=bool(_cfg("MONGO_URI")),
        configured=configured,
        error=error,
        success=success,
    )


# ── auth ──────────────────────────────────────────────────────────────────────

@app.route("/auth/bot")
def bot_auth():
    token    = request.args.get("token", "").strip()
    next_url = _safe_next_url(request.args.get("next"), "/")
    if not token:
        return redirect(url_for("index") + "?error=1")

    try:
        from waifu.webtoken import consume_token
    except ImportError:
        import sys, os as _os
        sys.path.insert(0, _os.path.dirname(_os.path.dirname(__file__)))
        try:
            from waifu.webtoken import consume_token  # type: ignore
        except ImportError:
            from webtoken import consume_token  # type: ignore

    doc = consume_token(token)
    if not doc:
        return redirect(url_for("index") + "?error=expired")

    if not valid_user_id(doc.get("user_id")):
        return redirect(url_for("index", error="expired"))
    uid   = int(doc["user_id"])
    fname = doc.get("first_name", "")
    uname = doc.get("username",   "")
    if get_db().is_web_banned(uid):
        session.clear()
        session["user_id"] = uid
        return _banned_response()
    get_db().ensure_user(uid, fname, uname)
    session.clear()
    session.permanent     = True
    session["user_id"]    = uid
    session["first_name"] = fname
    session["username"]   = uname
    session["photo_url"]  = doc.get("photo_url", "")
    return redirect(next_url)


@app.route("/auth/telegram")
def telegram_auth():
    data = dict(request.args)
    next_url = _safe_next_url(session.pop("login_next", None), "/")
    if not verify_telegram_login(data):
        return redirect(url_for("index") + "?error=1")
    uid   = int(data["id"])
    fname = data.get("first_name", "")
    uname = data.get("username",   "")
    if get_db().is_web_banned(uid):
        session.clear()
        session["user_id"] = uid
        return _banned_response()
    get_db().ensure_user(uid, fname, uname)
    session.clear()
    session.permanent     = True
    session["user_id"]    = uid
    session["first_name"] = fname
    session["username"]   = uname
    session["photo_url"]  = data.get("photo_url", "")
    return redirect(next_url)


@app.route("/auth/webapp", methods=["POST"])
def webapp_auth():
    """Validate Telegram Mini App initData and create a session."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid login request"), 400
    token = _bot_token()
    if not token:
        return jsonify(ok=False, error="Telegram login is not configured yet"), 503
    tg_user = verify_webapp_data(data.get("initData"), token)
    if not tg_user:
        return jsonify(ok=False, error="Login expired or invalid. Reopen the app from Telegram."), 403
    uid = int(tg_user["id"])
    if get_db().is_web_banned(uid):
        session.clear()
        session["user_id"] = uid
        return _banned_response()
    get_db().ensure_user(uid, tg_user.get("first_name", ""), tg_user.get("username", ""))
    session.clear()
    session.permanent = True
    session.update(user_id=uid, first_name=tg_user.get("first_name", ""),
                   username=tg_user.get("username", ""), photo_url=tg_user.get("photo_url", ""))
    return jsonify(ok=True, redirect=_safe_next_url(data.get("next"), "/"))


@app.route("/logout", methods=["POST"])
def logout():
    presence_id = session.get("presence_id")
    if presence_id:
        try:
            get_db().release_admission_presence(presence_id, CAPACITY_LIMIT, session.get("user_id"))
        except Exception:
            pass
    session.clear()
    return redirect(url_for("index"))


@app.route("/capacity-status")
def capacity_status():
    if "user_id" not in session:
        return jsonify(admitted=False, authenticated=False, active=0, limit=CAPACITY_LIMIT), 401
    if is_owner():
        return jsonify(admitted=True, owner=True, active=0, limit=CAPACITY_LIMIT)
    try:
        return jsonify(_admission_state())
    except Exception:
        app.logger.exception("Mini App admission status failed")
        return jsonify(admitted=False, active=0, limit=CAPACITY_LIMIT,
                       waiting=0, position=0, unavailable=True), 503


@app.route("/capacity-release", methods=["POST"])
def capacity_release():
    presence_id = session.get("presence_id")
    if presence_id:
        try:
            get_db().release_admission_presence(presence_id, CAPACITY_LIMIT, session.get("user_id"))
        except Exception:
            pass
    return ("", 204)


# ── robot verification ─────────────────────────────────────────────────────────
@app.route("/verify", methods=["GET", "POST"])
def verify_gate():
    return redirect(url_for("index"))


# ── pages ─────────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    if request.args.get("next"):
        session["login_next"] = _safe_next_url(request.args.get("next"), "/")
    user = current_user()
    if user:
        stored = get_db().get_profile(int(user["id"])) or {}
        user["first_name"] = stored.get("first_name") or user["first_name"]
        photo = stored.get("photo_url") or stored.get("avatar") or user.get("photo_url")
        user["photo_url"] = media_url(photo) if photo else ""
    event = _event_public(_event_config())
    return render_template(
        "index.html", bot_username=_bot_username(), user=user,
        welcome_slides=[url_for("welcome_media", index=i, v=slide.get("version")) for i, slide in enumerate(display_state(get_db())["slides"])],
        is_owner=is_owner(), event=event, event_active=event.get("enabled") is True,
    )


@app.route("/event")
@login_required
def event_page():
    config = _event_config()
    db = get_db(); uid = int(session["user_id"])
    balance = db.get_balance(uid)
    box_state = _event_redeem_cards(config, db, uid)
    return render_template("event.html", user=current_user(), event=_event_public(config),
                           balance=balance, balance_display=usd(balance),
                           event_keys=box_state["event_keys"], redeem_cards=box_state["cards"])


@app.route("/api/event/state", methods=["GET"])
@api_login_required
def api_event_state():
    config = _event_config()
    state = _event_redeem_cards(config, get_db(), int(session["user_id"]))
    return jsonify(ok=True, event_keys=state["event_keys"], cards=state["cards"])


@app.route("/api/event/draw", methods=["POST"])
@api_login_required
def api_event_draw():
    try:
        return _process_event_draw()
    except PyMongoError as error:
        app.logger.warning("Event draw temporarily failed: %s", type(error).__name__)
        return jsonify(ok=False, retryable=True,
                       error="Event server is busy. Retry this same draw; completed requests will not be charged twice."), 503


def _process_event_draw():
    data = request.get_json(silent=True) or {}
    count = data.get("count")
    if isinstance(count, bool) or count not in (1, 10):
        return jsonify(ok=False, error="Choose 1 draw or 10 draw"), 400
    raw_request_id = str(data.get("request_id") or "").strip()
    if raw_request_id:
        try:
            request_id = str(uuid.UUID(raw_request_id))
        except (ValueError, AttributeError, TypeError):
            return jsonify(ok=False, error="Invalid draw request. Refresh the page and try again."), 400
    else:
        request_id = str(uuid.uuid4())  # Compatibility with previously cached clients.

    uid = int(session["user_id"])
    db = get_db()
    config = _event_config()
    if not config.get("enabled"):
        prior = db.get_event_draw_result(uid, request_id)
        if prior:
            prior["balance_display"] = usd(prior["balance"])
            return jsonify(prior)
        return jsonify(ok=False, error="This event is closed"), 403

    rarity_weights = []
    for item in config.get("rarity_weights", []):
        if not isinstance(item, dict) or item.get("rarity") not in EVENT_RARITIES:
            continue
        try: weight = float(item.get("weight", 0) or 0)
        except (TypeError, ValueError): continue
        if math.isfinite(weight) and weight > 0:
            rarity_weights.append((item["rarity"], weight))

    event_weights = []
    for item in config.get("event_cards", []):
        if not isinstance(item, dict): continue
        try: weight = float(item.get("weight", 0) or 0)
        except (TypeError, ValueError): continue
        card_id = str(item.get("id", "")).strip()
        if math.isfinite(weight) and weight > 0 and card_id:
            event_weights.append((card_id, weight))

    configured_money = []
    for item in config.get("money_rewards", []):
        if not isinstance(item, dict): continue
        kind = item.get("kind")
        try: weight = float(item.get("weight", 0) or 0)
        except (TypeError, ValueError): continue
        if not math.isfinite(weight) or weight <= 0: continue
        if kind == "thanks":
            configured_money.append({"kind": "thanks", "amount": 0, "label": "Thank You", "percent": weight})
        elif kind == "money":
            raw_amount = item.get("amount", 0)
            try:
                if isinstance(raw_amount, bool) or (isinstance(raw_amount, float) and not raw_amount.is_integer()):
                    continue
                amount = int(raw_amount)
            except (TypeError, ValueError, OverflowError):
                continue
            if 1 <= amount <= MAX_EVENT_CASH_REWARD_CENTS:
                configured_money.append({"kind": "money", "amount": amount, "label": usd(amount), "percent": weight})

    cards = db.get_event_draw_characters(
        [rarity for rarity, _ in rarity_weights], [card_id for card_id, _ in event_weights],
    )
    rarity_pools = {}
    event_cards = {}
    for card in cards:
        rarity_pools.setdefault(_event_rarity_key(card.get("rarity")), []).append(card)
        card_id = str(card.get("id", "")).strip()
        if card_id:
            event_cards.setdefault(card_id, card)

    prizes = []
    for rarity, weight in rarity_weights:
        pool = rarity_pools.get(_event_rarity_key(rarity), [])
        if pool:
            prizes.append({"kind": "rarity", "rarity": rarity, "cards": pool, "percent": weight})
    for card_id, weight in event_weights:
        card = event_cards.get(card_id)
        if card:
            prizes.append({"kind": "event", "cards": [card], "percent": weight})

    card_weight = sum(prize["percent"] for prize in prizes)
    money_weight = sum(prize["percent"] for prize in configured_money)
    if money_weight > 0 and money_weight < card_weight * 1.5:
        scale = card_weight * 1.5 / money_weight
        for prize in configured_money:
            prize["percent"] *= scale
    prizes.extend(configured_money)
    if not prizes:
        return jsonify(ok=False, error="No event rewards are configured"), 409
    try:
        cost = max(0, int(config.get("cost_1" if count == 1 else "cost_10", 0) or 0))
    except (TypeError, ValueError, OverflowError):
        return jsonify(ok=False, error="Event draw cost is invalid. Please contact the owner."), 409

    rewards = []
    cards_to_add = []
    cash_total = 0
    for _ in range(count):
        picked, _ = _pick_prize(prizes)
        if picked["kind"] in {"money", "thanks"}:
            if picked["kind"] == "money":
                cash_total += picked["amount"]
            rewards.append({"kind": picked["kind"], "amount": picked["amount"], "label": picked["label"], "rarity": picked["kind"], "event_card": False})
            continue
        master = random.choice(picked["cards"])
        card = dict(master)
        card["image_url"] = media_url(next((card.get(key) for key in ("image_url", "img_url", "photo_url", "photo", "image") if card.get(key)), ""), "") or ""
        reward = {key: card.get(key, "") for key in ("id", "name", "rarity", "image_url")}
        reward["kind"] = "card"
        reward["event_card"] = picked["kind"] == "event"
        reward["rarity"] = reward["rarity"] or "Common"
        cards_to_add.append({**reward, "event_id": str(config.get("title", "event")), "obtained_at": int(time.time())})
        rewards.append(reward)

    result = db.settle_event_draw(
        uid, cost, cash_total, _event_key_id(config), 1 if count == 10 else 0,
        rewards, cards_to_add, request_id,
    )
    if not result.get("ok"):
        return jsonify(ok=False, error=result.get("error", "Unable to complete this draw"),
                       balance=result.get("balance"), balance_display=usd(result["balance"]) if result.get("balance") is not None else None), 402
    result["balance_display"] = usd(result["balance"])
    return jsonify(result)


@app.route("/api/event/claim", methods=["POST"])
@api_login_required
def api_event_claim():
    config = _event_config()
    data = request.get_json(silent=True) or {}
    card_id = str(data.get("card_id", "")).strip()
    if not card_id or len(card_id) > 100:
        return jsonify(ok=False, error="Choose a valid Event Card"), 400
    configured = config.get("event_cards", [])
    configured = configured if isinstance(configured, list) else []
    event_card = next((item for item in configured if isinstance(item, dict) and str(item.get("id", "")).strip() == card_id), None)
    if not event_card:
        return jsonify(ok=False, error="This card is not part of the current event"), 404
    db = get_db(); uid = int(session["user_id"])
    master = db.get_char_by_id(card_id)
    if not master:
        return jsonify(ok=False, error="Event Card is unavailable"), 404
    required_keys = _normalize_event_key_cost(event_card.get("keys_required", 6))
    image = next((master.get(key) for key in ("image_url", "img_url", "photo_url", "photo", "image") if master.get(key)), "")
    reward = {key: master.get(key, "") for key in ("id", "name", "rarity")}
    reward.update({
        "kind": "card",
        "image_url": media_url(image, "") or "",
        "event_card": True,
        "event_id": str(config.get("title", "event")),
        "event_key_claimed": True,
        "obtained_at": int(time.time()),
    })
    result = db.claim_event_card(uid, _event_key_id(config), card_id, required_keys, reward)
    if not result.get("ok"):
        status = 409 if "already" in result.get("error", "").lower() else 402
        return jsonify(ok=False, error=result.get("error", "Unable to redeem Event Card"),
                       event_keys=result.get("event_keys", 0)), status
    return jsonify(ok=True, card=reward, event_keys=result["event_keys"])


@app.route("/event-media/<kind>")
def event_media(kind):
    if kind not in {"background", "music", "sfx"}: abort(404)
    data = _cfg("EVENT_" + kind.upper() + "_B64", "")
    if not data: abort(404)
    try:
        raw = base64.b64decode(data)
    except (ValueError, TypeError): abort(404)
    return send_file(io.BytesIO(raw), mimetype=_cfg("EVENT_" + kind.upper() + "_MIME", "application/octet-stream"), max_age=300)


@app.route("/api/profile")
@api_login_required
def api_profile():
    user = current_user()
    stored = get_db().get_profile(int(user["id"])) or {}
    photo = stored.get("photo_url") or stored.get("avatar") or user.get("photo_url")
    return jsonify(ok=True, photo_url=media_url(photo) if photo else "",
                   first_name=stored.get("first_name") or user.get("first_name", ""))


def _settle_expired_auctions(db):
    # Retained for explicit operator use only; no request invokes settlement.
    for listing in db.get_auctions(time.time(), limit=25, expired=True):
        db.close_auction(str(listing.get("_id", "")), listing.get("seller_id"), by_admin=True)


@app.route("/card-update")
def card_update_page():
    if not _card_update_allowed():
        abort(404)
    return render_template("card_update.html", user=current_user(), is_owner=is_owner())


@app.route("/clean")
@login_required
def clean_page():
    db = get_db()
    job = db.get_clean_job(session["user_id"])
    if not db.get_clean_show() and not (job and job["done"] < len(job["items"])):
        abort(404)
    cards = {}
    for c in db.get_harem(session["user_id"]):
        price = clean_price(c.get("rarity"))
        if not price:
            continue
        key = str(c.get("id"))
        if key not in cards:
            cards[key] = {**c, **_format_char_media(c), "count": 0, "refund": price}
        cards[key]["count"] += 1
    return render_template("clean.html", user=current_user(), cards=list(cards.values()),
                           job=job)


@app.route("/api/clean", methods=["GET", "POST"])
@api_login_required
def api_clean():
    db = get_db()
    uid = session["user_id"]
    if request.method == "GET":
        return jsonify(ok=True, job=db.get_clean_job(uid))
    data = request.get_json(silent=True) or {}
    job_id = data.get("job_id")
    if not isinstance(job_id, str) or not re.fullmatch(r"[a-zA-Z0-9-]{16,64}", job_id):
        return jsonify(ok=False, error="Invalid batch ID"), 400
    try:
        if data.get("action") == "start":
            if not db.get_clean_show():
                return jsonify(ok=False, error="Cleaning is hidden"), 403
            selected = data.get("selected")
            if (not isinstance(selected, list) or not 1 <= len(selected) <= 100 or
                    any(not isinstance(cid, str) or not cid or len(cid) > 100 for cid in selected)):
                return jsonify(ok=False, error="Select between 1 and 100 cards"), 400
            job = db.prepare_clean_job(uid, job_id, data.get("previous_id"), selected)
        elif data.get("action") == "step":
            index = data.get("index")
            if type(index) is not int or index < 0:
                return jsonify(ok=False, error="Invalid queue position"), 400
            # Already confirmed batches may finish after the owner hides Clean.
            job = db.step_clean_job(uid, job_id, index)
        else:
            return jsonify(ok=False, error="Invalid cleaning action"), 400
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 409
    return jsonify(ok=True, job=job)


@app.route("/api/admin/clean/show", methods=["POST"])
def admin_clean_show():
    if not is_owner():
        return jsonify(ok=False, error="Unauthorized"), 403
    show = (request.get_json(silent=True) or {}).get("show")
    if type(show) is not bool:
        return jsonify(ok=False, error="Choose show or hide"), 400
    get_db().set_clean_show(show)
    return jsonify(ok=True, show=show)


@app.route("/admin")
def admin():
    if not is_owner():
        abort(403)
    db       = get_db()
    # A bounded lookahead avoids loading the entire inventory or settling auctions.
    per_page = 10
    max_page = ((2**63 - 1) // per_page) + 1  # Mongo skip is a signed 64-bit value.
    listings_page = min(max_page, max(1, request.args.get("listings_page", 1, type=int)))
    listing_rows = db.get_listings((listings_page - 1) * per_page, per_page + 1)
    listings_has_next = len(listing_rows) > per_page
    listings = [_fmt_listing(row) for row in listing_rows[:per_page]]
    wheel_prizes = db.get_wheel_prizes()
    wheel_show   = db.get_wheel_show()
    rocket_show  = db.get_rocket_show()
    card_update_show = db.get_card_update_show()
    daily_quota = db.get_daily_rarity_quota()
    daily_rarity_rows = [
        {"key": rarity, "limit": daily_quota["limits"].get(rarity, DAILY_RARITY_UNLIMITED),
         "used": daily_quota["used"].get(rarity, 0)}
        for rarity in DAILY_RARITY_KEYS
    ]
    rocket_pool  = db.get_rocket_pool()
    wheel_codes  = db.get_redeem_codes()
    for c in wheel_codes:
        c.pop("_id", None)
    page_config = all_config()
    try:
        if db.get_ad_banner():
            page_config["AD_BANNER_URL"] = url_for("ad_banner_media")
    except PyMongoError as error:
        # The admin page remains useful when this optional media lookup times out.
        app.logger.warning("Admin ad banner lookup failed; continuing without banner: %s",
                           type(error).__name__)
    return render_template("admin.html",
                           user=current_user(), listings=listings,
                           listings_page=listings_page, listings_has_next=listings_has_next,
                           config=page_config,
                           welcome_slides=db.get_welcome_slides(),
                           bot_username=_bot_username(),
                           wheel_prizes=wheel_prizes,
                           wheel_show=wheel_show,
                            wheel_codes=wheel_codes,
                           lucky_pool_balance=usd(db.get_lucky_pool()),
                           auction_quota=db.get_auction_quota(),
                           maintenance_mode=_cfg("MAINTENANCE_MODE", "0") == "1",
                           rocket_show=rocket_show,
                           card_update_show=card_update_show,
                           daily_rarity_rows=daily_rarity_rows,
                           daily_quota_date=daily_quota["date"],
                           rocket_pool_balance=usd(rocket_pool), event=_event_public(_event_config()))


# ── API: bot status proxy ─────────────────────────────────────────────────────

@app.route("/api/bot-status")
def api_bot_status():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    api_url = _bot_api_url()
    api_key = _bot_api_key()
    if not api_url:
        return jsonify({"ok": False, "error": "BOT_API_URL not configured"})
    try:
        r = _req.get(
            f"{api_url}/api/stats",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=5,
        )
        return jsonify(r.json())
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# ── API: save settings (admin) ────────────────────────────────────────────────

@app.route("/api/admin/settings", methods=["POST"])
def api_admin_settings():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    data   = request.get_json(force=True) or {}
    fields = ["BOT_USERNAME", "OWNER_ID", "DB_NAME",
              "BOT_API_URL", "BOT_API_KEY", "MARKET_URL",
              "SUPPORT_CHAT", "UPDATE_CHAT", "AD_BANNER_URL",
              "AD_BANNER_LINK", "ADSGRAM_BLOCK_ID", "BRAND_ANIMATION"]
    to_save = {k: str(data[k]).strip() for k in fields if k in data and str(data[k]).strip()}
    if "ADSGRAM_BLOCK_ID" in data:
        block_id = str(data["ADSGRAM_BLOCK_ID"]).strip()
        if len(block_id) > 128 or any(ord(char) < 32 for char in block_id):
            return jsonify(ok=False, error="Adsgram block ID must be at most 128 characters on one line."), 400
        to_save["ADSGRAM_BLOCK_ID"] = block_id
    if "ADSGRAM_ENABLED" in data:
        enabled = data["ADSGRAM_ENABLED"]
        if not isinstance(enabled, bool):
            return jsonify(ok=False, error="Adsgram enabled must be true or false."), 400
        to_save["ADSGRAM_ENABLED"] = "1" if enabled else "0"
    for key, limit in (("SITE_TITLE", 40), ("SITE_SUBTITLE", 64)):
        if key not in data:
            continue
        value = data[key]
        if not isinstance(value, str):
            return jsonify(ok=False, error="Brand text must be plain text."), 400
        value = value.strip()
        if len(value) > limit or any(ord(char) < 32 for char in value):
            return jsonify(ok=False, error=f"{key} must be at most {limit} characters on one line."), 400
        if key == "SITE_TITLE" and not value:
            return jsonify(ok=False, error="App name is required."), 400
        to_save[key] = value

    if not to_save:
        return jsonify({"ok": False, "error": "Nothing to save"})
    _cfg_save(to_save)
    _cfg_reload()
    return jsonify({"ok": True})

@app.route("/api/admin/maintenance", methods=["POST"])
def api_admin_maintenance():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled", False))
    _cfg_save({"MAINTENANCE_MODE": "1" if enabled else "0"})
    _cfg_reload()
    return jsonify({"ok": True, "enabled": enabled})
@app.route("/api/admin/lucky-buy", methods=["POST"])
def admin_lucky_buy_switch():
    if not is_owner(): return jsonify(ok=False, error="Unauthorized"), 403
    enabled = (request.get_json(silent=True) or {}).get("enabled")
    if not isinstance(enabled, bool): return jsonify(ok=False, error="Expected enabled boolean"), 400
    _cfg_save({"LUCKY_BUY_ENABLED": "1" if enabled else "0"})
    return jsonify(ok=True, enabled=enabled)


@app.route('/api/admin/pool/reset', methods=['POST'])
@rocket_serialized
def admin_reset_pool():
    if not is_owner(): return jsonify(ok=False, error='Unauthorized'), 403
    pool = (request.get_json(silent=True) or {}).get('pool')
    if pool not in {'lucky', 'rocket'}: return jsonify(ok=False, error='Choose a pool'), 400
    get_db().reset_web_pool(pool)
    return jsonify(ok=True, pool=pool, balance='$0.00')


@app.route("/api/admin/web-ban", methods=["POST"])
def admin_web_ban():
    if not is_owner(): return jsonify(ok=False, error="Unauthorized"), 403
    data = request.get_json(silent=True) or {}
    if not valid_user_id(data.get("user_id")) or not isinstance(data.get("banned"), bool):
        return jsonify(ok=False, error="Enter a valid Telegram user ID"), 400
    uid = int(data["user_id"])
    if uid == int(_owner_id()): return jsonify(ok=False, error="The owner cannot be banned"), 400
    get_db().set_web_ban(uid, data["banned"])
    return jsonify(ok=True, user_id=uid, banned=data["banned"])


# ── API: admin delist ─────────────────────────────────────────────────────────

@app.route("/api/admin/delist/<listing_id>", methods=["DELETE", "POST"])
def api_admin_delist(listing_id):
    if not (_check_api_key() or is_owner()):
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    result = get_db().delist_listing(listing_id, by_admin=True)
    return jsonify({"ok": bool(result)})


@app.route("/api/admin/listings")
def api_admin_listings():
    if not (_check_api_key() or is_owner()):
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    listings = [_listing_json_safe(_fmt_listing(l)) for l in get_db().all_listings()]
    return jsonify({"ok": True, "count": len(listings), "listings": listings})


# ── logo, welcome slides, and popup ad media (database-backed) ─────────────────

ALLOWED_IMG = {"image/png", "image/jpeg", "image/gif", "image/webp"}
ALLOWED_AD_MEDIA = ALLOWED_IMG | {"video/mp4", "video/webm", "video/quicktime", "video/ogg"}
MAX_AD_MEDIA_BYTES = (4 if IS_VERCEL else 25) * 1024 * 1024
MAX_LOGO_UPLOAD_BYTES = (4 if IS_VERCEL else 5) * 1024 * 1024
MAX_WELCOME_UPLOAD_BYTES = (4 if IS_VERCEL else 8) * 1024 * 1024
MAX_WELCOME_STORED_BYTES = 180 * 1024
MAX_WELCOME_SLIDES = 5

def _stored_media_response(item):
    fingerprint = hashlib.sha256(item["data"].encode()).hexdigest()
    version = request.args.get("v")
    if version and version != fingerprint:
        abort(404)
    data = base64.b64decode(item["data"])
    if IS_VERCEL and len(data) > _MAX_MEDIA_BYTES:
        return _serve_no_image()
    response = send_file(io.BytesIO(data), mimetype=item.get("mime", "image/webp"),
                         etag=hashlib.sha256(data).hexdigest(), conditional=True)
    response.headers["Cache-Control"] = "public, max-age=2592000, immutable" if version else "public, no-cache"
    response.headers["Vercel-CDN-Cache-Control"] = "public, s-maxage=2592000" if version else "no-store"
    return response


@app.route("/site-logo")
def site_logo():
    try:
        logo = get_db().get_logo()
        if logo:
            return _stored_media_response(logo)
    except Exception:
        pass
    abort(404)


@app.route("/admin/logo", methods=["POST"])
def admin_logo_upload():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    f = request.files.get("logo")
    if not f or not f.content_type or f.content_type not in ALLOWED_IMG:
        return jsonify({"ok": False, "error": "Invalid file"})
    raw = f.read(MAX_LOGO_UPLOAD_BYTES + 1)
    if len(raw) > MAX_LOGO_UPLOAD_BYTES:
        return jsonify(ok=False, error=f"Logo must be {MAX_LOGO_UPLOAD_BYTES // (1024 * 1024)} MB or smaller."), 400
    try:
        with Image.open(io.BytesIO(raw)) as logo:
            if logo.width * logo.height > 25_000_000:
                return jsonify(ok=False, error="Logo dimensions are too large."), 400
            logo.thumbnail((512, 512))
            output = io.BytesIO()
            logo.convert("RGBA").save(output, format="WEBP", quality=88)
    except (OSError, ValueError, Image.DecompressionBombError):
        return jsonify(ok=False, error="Choose a valid PNG, JPEG, GIF or WebP image."), 400
    data_b64 = base64.b64encode(output.getvalue()).decode()
    get_db().set_logo(data_b64, "image/webp")
    return jsonify({"ok": True, "url": url_for("site_logo")})


@app.route("/admin/logo/delete", methods=["POST"])
def admin_logo_delete():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    get_db().delete_logo()
    return jsonify({"ok": True})


@app.route("/welcome-media/<int:index>")
def welcome_media(index):
    try:
        slide = get_db().get_welcome_slide(index)
        return _stored_media_response(slide)
    except (IndexError, KeyError, ValueError, TypeError):
        abort(404)


@app.route("/admin/welcome", methods=["POST"])
def admin_welcome_upload():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    f = request.files.get("welcome")
    if not f or f.content_type not in ALLOWED_IMG:
        return jsonify({"ok": False, "error": "Please upload a PNG, JPG, GIF, or WebP image."})
    slides = get_db().get_welcome_slides()
    if len(slides) >= MAX_WELCOME_SLIDES:
        return jsonify({"ok": False, "error": "Keep up to 5 welcome images. Remove one before adding another."}), 400
    raw = f.read(MAX_WELCOME_UPLOAD_BYTES + 1)
    if not raw or len(raw) > MAX_WELCOME_UPLOAD_BYTES:
        return jsonify({"ok": False, "error": f"Image is empty or larger than {MAX_WELCOME_UPLOAD_BYTES // (1024 * 1024)} MB."})
    try:
        image = Image.open(io.BytesIO(raw)).convert("RGB")
        image.thumbnail((1400, 700), Image.Resampling.LANCZOS)
        quality = 82
        out = io.BytesIO()
        image.save(out, format="WEBP", quality=quality, method=6, optimize=True)
        while out.tell() > MAX_WELCOME_STORED_BYTES and quality > 45:
            quality -= 7
            out = io.BytesIO()
            image.save(out, format="WEBP", quality=quality, method=6, optimize=True)
        slides.append({"data": base64.b64encode(out.getvalue()).decode(), "mime": "image/webp"})
        get_db().set_welcome_slides(slides)
        return jsonify({"ok": True, "url": url_for("welcome_media", index=len(slides) - 1), "count": len(slides)})
    except Exception:
        return jsonify({"ok": False, "error": "Could not process this image."}), 400


@app.route("/admin/welcome/<int:index>/delete", methods=["POST"])
def admin_welcome_delete(index):
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    slides = get_db().get_welcome_slides()
    if index < 0 or index >= len(slides):
        return jsonify({"ok": False, "error": "Welcome image not found."}), 404
    get_db().delete_welcome_slide(index)
    return jsonify({"ok": True})


@app.route("/ad-banner-media")
def ad_banner_media():
    try:
        ad = get_db().get_ad_banner()
        if ad:
            return _stored_media_response(ad)
    except Exception:
        pass
    abort(404)


@app.route("/admin/ad-banner", methods=["POST"])
def admin_ad_banner_upload():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    f = request.files.get("ad_banner")
    if not f or not f.content_type or f.content_type not in ALLOWED_AD_MEDIA:
        return jsonify({"ok": False, "error": "Please upload a valid image or video file."})
    data = f.read(MAX_AD_MEDIA_BYTES + 1)
    if not data:
        return jsonify({"ok": False, "error": "The uploaded file is empty."})
    if len(data) > MAX_AD_MEDIA_BYTES:
        return jsonify({"ok": False, "error": f"File is too large. Maximum size is {MAX_AD_MEDIA_BYTES // (1024 * 1024)} MB."})
    data_b64 = base64.b64encode(data).decode()
    get_db().set_ad_banner(data_b64, f.content_type)
    return jsonify({"ok": True, "url": url_for("ad_banner_media"), "mime": f.content_type})


@app.route("/admin/ad-banner/delete", methods=["POST"])
def admin_ad_banner_delete():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    get_db().delete_ad_banner()
    _cfg_save({"AD_BANNER_URL": ""})
    _cfg_reload()
    return jsonify({"ok": True})


@app.route("/api/admin/event", methods=["POST"])
def api_admin_event():
    if not is_owner(): return jsonify(ok=False, error="Unauthorized"), 403
    data = request.get_json(silent=True) or {}
    current = _event_config()
    rarity_weights = data.get("rarity_weights", current["rarity_weights"])
    event_cards = data.get("event_cards", current["event_cards"])
    money_rewards = data.get("money_rewards", current["money_rewards"])
    if not isinstance(rarity_weights, list) or len(rarity_weights) > len(EVENT_RARITIES):
        return jsonify(ok=False, error="Invalid rarity weight list"), 400
    clean_rarities = []
    for item in rarity_weights:
        if not isinstance(item, dict) or item.get("rarity") not in EVENT_RARITIES:
            return jsonify(ok=False, error="Choose a valid rarity"), 400
        try: weight = float(item.get("weight", 0))
        except (TypeError, ValueError): return jsonify(ok=False, error="Rarity weight must be a number"), 400
        if weight < 0: return jsonify(ok=False, error="Drop rates cannot be negative"), 400
        clean_rarities.append({"rarity": item["rarity"], "weight": weight})
    if not isinstance(event_cards, list) or len(event_cards) > 100:
        return jsonify(ok=False, error="Event Cards must be a list of at most 100 entries"), 400
    clean_event_cards = []
    seen_event_card_ids = set()
    for card in event_cards:
        if not isinstance(card, dict) or not str(card.get("id", "")).strip():
            return jsonify(ok=False, error="Each Event Card row needs an existing Card ID"), 400
        card_id = str(card["id"]).strip()[:100]
        master = get_db().get_char_by_id(card_id)
        if not master:
            return jsonify(ok=False, error=f"Event Card ID not found: {card_id}"), 400
        card_id = str(master.get("id") or card_id).strip()[:100]
        if card_id in seen_event_card_ids:
            return jsonify(ok=False, error=f"Duplicate Event Card ID: {card_id}"), 400
        seen_event_card_ids.add(card_id)
        try: weight = float(card.get("weight", 0))
        except (TypeError, ValueError): return jsonify(ok=False, error="Event Card weight must be a number"), 400
        if not math.isfinite(weight) or weight < 0: return jsonify(ok=False, error="Drop rates must be finite and non-negative"), 400
        raw_keys_required = card.get("keys_required", 6)
        try:
            if isinstance(raw_keys_required, bool) or (isinstance(raw_keys_required, float) and not raw_keys_required.is_integer()):
                raise ValueError
            keys_required = int(raw_keys_required)
        except (TypeError, ValueError, OverflowError):
            return jsonify(ok=False, error=f"Event Card cost must be a whole number from 1 to {MAX_EVENT_REDEEM_KEY_COST} keys"), 400
        if not 1 <= keys_required <= MAX_EVENT_REDEEM_KEY_COST:
            return jsonify(ok=False, error=f"Event Card cost must be a whole number from 1 to {MAX_EVENT_REDEEM_KEY_COST} keys"), 400
        clean_event_cards.append({"id": card_id, "weight": weight, "event_card": True, "keys_required": keys_required})
    if not isinstance(money_rewards, list) or len(money_rewards) > 5:
        return jsonify(ok=False, error="Money rewards must be a list of at most 5 entries"), 400
    clean_money_rewards = []
    for reward in money_rewards:
        if not isinstance(reward, dict):
            return jsonify(ok=False, error="Invalid money reward"), 400
        kind = reward.get("kind")
        if kind == "thanks":
            amount = 0
        elif kind == "money":
            raw_amount = reward.get("amount", 0)
            try:
                if isinstance(raw_amount, bool) or (isinstance(raw_amount, float) and not raw_amount.is_integer()):
                    raise ValueError
                amount = int(raw_amount)
            except (TypeError, ValueError, OverflowError):
                return jsonify(ok=False, error="Cash reward must be from $0.01 to $1,000.00 in cents"), 400
            if not 1 <= amount <= MAX_EVENT_CASH_REWARD_CENTS:
                return jsonify(ok=False, error="Cash reward must be from $0.01 to $1,000.00"), 400
        else:
            return jsonify(ok=False, error="Choose Thank You or a cash reward"), 400
        try: weight = float(reward.get("weight", 0))
        except (TypeError, ValueError): return jsonify(ok=False, error="Reward weight must be a number"), 400
        if not math.isfinite(weight) or weight < 0:
            return jsonify(ok=False, error="Reward weights must be finite and non-negative"), 400
        clean_money_rewards.append({"kind": kind, "amount": amount, "weight": weight})
    for key in ("cost_1", "cost_10"):
        try: data[key] = max(0, int(round(float(data.get(key, current[key])))))
        except (TypeError, ValueError): return jsonify(ok=False, error="Draw cost must be a number"), 400
    updated = {"enabled": bool(data.get("enabled", current["enabled"])), "title": str(data.get("title", current["title"])).strip()[:80], "description": str(data.get("description", current["description"])).strip()[:240], "cost_1": data["cost_1"], "cost_10": data["cost_10"], "ends_at": str(data.get("ends_at", current.get("ends_at", "")))[:80], "background_url": str(data.get("background_url", current.get("background_url", "")))[:500], "music_url": str(data.get("music_url", current.get("music_url", "")))[:500], "sfx_url": str(data.get("sfx_url", current.get("sfx_url", "")))[:500], "rarity_weights": clean_rarities, "money_rewards": clean_money_rewards, "event_cards": clean_event_cards, "event_key_cost_version": 2}
    _cfg_save({"EVENT_CONFIG": json.dumps(updated, ensure_ascii=False)})
    _cfg_reload()
    return jsonify(ok=True, event=_event_public(updated))


@app.route("/admin/event-media/<kind>", methods=["POST"])
def admin_event_media(kind):
    if not is_owner(): return jsonify(ok=False, error="Unauthorized"), 403
    if kind not in {"background", "music", "sfx"}: return jsonify(ok=False, error="Invalid asset type"), 400
    upload = request.files.get("file")
    allowed = {"background": {"image/png", "image/jpeg", "image/webp", "image/gif"}, "music": {"audio/mpeg", "audio/ogg", "audio/wav", "audio/webm"}, "sfx": {"audio/mpeg", "audio/ogg", "audio/wav", "audio/webm"}}[kind]
    if not upload or upload.content_type not in allowed: return jsonify(ok=False, error="Unsupported media type"), 400
    raw = upload.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024: return jsonify(ok=False, error="Asset must be 4 MB or smaller"), 400
    _cfg_save({"EVENT_" + kind.upper() + "_B64": base64.b64encode(raw).decode(), "EVENT_" + kind.upper() + "_MIME": upload.content_type})
    return jsonify(ok=True, url=url_for("event_media", kind=kind))


# ── bot status ────────────────────────────────────────────────────────────────

_bot_status_cache = {}
_bot_status_lock = Lock()


@app.route("/bot-status")
def bot_status():
    api_url, api_key = _bot_api_url(), _bot_api_key()
    if not api_url or not api_key:
        return jsonify(online=False, reason="not_configured")
    cache_key = (api_url, api_key)
    with _bot_status_lock:
        cached = _bot_status_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 30:
            return jsonify(cached[1])
        result = {"online": False, "reason": "unreachable"}
        try:
            response = _req.get(f"{api_url}/api/ping",
                               headers={"Authorization": f"Bearer {api_key}"}, timeout=5)
            if response.status_code == 200:
                result = {"online": True}
        except _req.RequestException:
            pass
        _bot_status_cache.clear()
        _bot_status_cache[cache_key] = (time.monotonic(), result)
    return jsonify(result)


# ── Rocket game ───────────────────────────────────────────────────────────────

def _rocket_allowed():
    return bool(get_db().get_rocket_show())

def _rocket_crash_profile(pool_cents: int) -> dict:
    """Published virtual-coin crash distribution; probabilities sum to 1.0."""
    pool = max(0, int(pool_cents)) / 100
    if pool < 2000:
        return {"label": "Pool under $2,000", "max_x": 2.4,
                "ranges": [(1.0, 2.4, 0.95), (2.4, 2.4, 0.05)]}
    return {"label": "Pool $2,000+", "max_x": 120.0,
            "ranges": [(1.0, 5.0, 0.95), (5.0, 13.0, 0.04), (13.0, 20.0, 0.009), (20.0, 50.0, 0.000999), (50.0, 120.0, 0.000001)]}

def _rocket_choose_crash(pool_cents: int) -> tuple[float, dict]:
    profile = _rocket_crash_profile(pool_cents)
    pick = random.random(); cursor = 0.0
    for low, high, weight in profile["ranges"]:
        cursor += weight
        if pick <= cursor:
            return round(random.uniform(low, high), 2), profile
    low, high, _ = profile["ranges"][-1]
    return round(random.uniform(low, high), 2), profile

def _rocket_settle(state, now):
    crash_multiplier = float(state.get("crash_multiplier") or state.get("multiplier") or 1.0)
    state["phase"] = "SETTLED"
    state["settled_at"] = now
    # Keep the settled result visible long enough for every client poll to
    # render the crash point and each player's final result.
    state["settled_until"] = now + 3.0
    state["multiplier"] = round(crash_multiplier, 2)
    for bet in (state.get("bets") or {}).values():
        if bet.get("status") == "ACTIVE":
            bet.update({"status": "LOST", "multiplier": round(crash_multiplier, 2), "payout": 0})
    return state

def _rocket_phase(db, now=None):
    state = db.get_rocket_state()
    now = time.time() if now is None else now
    if not state or state.get("phase") is None or (
        state.get("phase") == "SETTLED" and now >= float(state.get("settled_until", 0))
    ):
        history = list((state or {}).get("history") or [])
        if state and state.get("phase") == "SETTLED" and state.get("crash_multiplier") is not None:
            history.insert(0, {"round_id": state.get("round_id"), "multiplier": float(state.get("crash_multiplier", 1.0)), "settled_at": state.get("settled_at", now), "cashouts": {uid: bet for uid, bet in state.get("bets", {}).items() if bet.get("status") == "CASHED_OUT"}})
        history = history[:10]
        round_id = secrets.token_urlsafe(10)
        state = {"round_id": round_id, "phase": "WAITING", "started_at": 0,
                 "ends_at": 0, "multiplier": 1.0, "crash_at": 0.0, "bets": {}, "history": history}
        db.set_rocket_state(state)
    elif state.get("phase") == "BETTING_OPEN" and now >= float(state.get("ends_at", 0)):
        state["phase"] = "RUNNING"; state["started_at"] = now
        crash_multiplier, profile = _rocket_choose_crash(db.get_rocket_pool())
        state["crash_multiplier"] = crash_multiplier; state["crash_profile"] = profile
        state["crash_at"] = now + max(0.2, (crash_multiplier - 1.0) / 0.22)
        db.set_rocket_state(state)
    elif state.get("phase") == "RUNNING" and now >= float(state.get("crash_at", 0)):
        _rocket_settle(state, now); db.set_rocket_state(state)
    return state

@app.route("/rocket")
@login_required
def rocket():
    if not _rocket_allowed(): abort(404)
    return render_template("rocket.html", user=current_user(), balance=get_db().get_balance(session["user_id"]))

@rocket_serialized
def _rocket_transition():
    return _rocket_phase(get_db(), g.rocket_action_at)


@app.route("/api/rocket/state")
@api_login_required
def api_rocket_state():
    db = get_db()
    if not _rocket_allowed(): return jsonify({"ok": False, "error": "Rocket is disabled"}), 404
    now = time.time()
    state = db.get_rocket_state()
    phase = state.get("phase")
    transition = (not phase or
                  phase == "BETTING_OPEN" and now >= float(state.get("ends_at", 0)) or
                  phase == "RUNNING" and now >= float(state.get("crash_at", 0)) or
                  phase == "SETTLED" and now >= float(state.get("settled_until", 0)))
    if transition:
        state = _rocket_transition()
        if not isinstance(state, dict):
            return state
    uid = str(session["user_id"])
    bet = state.get("bets", {}).get(uid)
    if state.get("phase") == "RUNNING":
        elapsed = max(0.0, now - float(state.get("started_at", now)))
        state["multiplier"] = round(1.0 + elapsed * 0.22, 2)
    multiplier = float(state.get("multiplier", 1.0))
    participants = []
    profiles = db.get_user_names({int(key) for key in (state.get("bets") or {})})
    for user_key, item in (state.get("bets") or {}).items():
        profile = profiles.get(int(user_key)) or {}
        amount = int(item.get("amount", 0)); payout = int(item.get("payout", round(amount * multiplier)))
        participants.append({"user_id": int(user_key), "name": profile.get("first_name") or profile.get("username") or "Player", "amount": amount, "status": item.get("status", "ACTIVE"), "payout": payout, "multiplier": item.get("multiplier", multiplier)})
    participants.sort(key=lambda x: x["amount"], reverse=True)
    return jsonify({"ok": True, "phase": state.get("phase"), "round_id": state.get("round_id"),
                    "ends_at": state.get("ends_at"), "started_at": state.get("started_at"),
                    "multiplier": multiplier, "crash_multiplier": state.get("crash_multiplier") if state.get("phase") == "SETTLED" else None, "history": [{k: v for k, v in item.items() if k != "cashouts"} for item in (state.get("history") or [])[:10]], "bet": bet, "participants": participants,
                    "balance": db.get_balance(session["user_id"]), "pool": db.get_rocket_pool(), "server_now": time.time()})

@app.route("/api/rocket/bet", methods=["POST"])
@api_login_required
@rocket_serialized
def api_rocket_bet():
    db = get_db()
    if not _rocket_allowed(): return jsonify({"ok": False, "error": "Rocket is disabled"}), 404
    state = _rocket_phase(db, g.rocket_action_at)
    requested_round = (request.get_json(silent=True) or {}).get("round_id")
    if requested_round and requested_round != state.get("round_id"):
        return jsonify(ok=False, error="Round changed. Please try again."), 409
    if state.get("phase") not in ("WAITING", "BETTING_OPEN"):
        return jsonify({"ok": False, "error": "Betting is closed"}), 409
    if state.get("phase") == "WAITING":
        state["phase"] = "BETTING_OPEN"; state["started_at"] = time.time(); state["ends_at"] = time.time() + 8
        db.set_rocket_state(state)
    data = request.get_json(silent=True) or {}
    try: amount = int(round(float(data.get("amount", 0)) * 100))
    except (TypeError, ValueError): amount = 0
    if amount <= 0: return jsonify({"ok": False, "error": "Enter a valid bet amount"}), 400
    uid = session["user_id"]; key = str(uid)
    if state.get("bets", {}).get(key): return jsonify({"ok": False, "error": "You already placed a bet"}), 409
    try:
        placed = db.place_rocket_bet(uid, amount, state.get("round_id"))
    except Exception:
        # Mongo transactions are required for this shared-wallet mutation. Do not
        # fall back to separate wallet/pool/round writes if transactions fail.
        app.logger.exception("Rocket bet transaction failed")
        return jsonify({"ok": False, "error": "Bet could not be placed. Please try again."}), 503
    if not placed.get("ok"):
        return jsonify({"ok": False, "error": placed["error"]}), placed.get("status", 409)
    return jsonify({"ok": True, "bet": placed["bet"], "balance": db.get_balance(uid), "pool": db.get_rocket_pool()})

@app.route("/api/rocket/cashout", methods=["POST"])
@api_login_required
@rocket_serialized
def api_rocket_cashout():
    db = get_db()
    if not _rocket_allowed(): return jsonify({"ok": False, "error": "Rocket is disabled"}), 404
    now = g.rocket_action_at
    state = _rocket_phase(db, now); uid = session["user_id"]; key = str(uid)
    requested_round = (request.get_json(silent=True) or {}).get("round_id")
    if requested_round and requested_round != state.get("round_id"):
        previous = next((row.get("cashouts", {}).get(key) for row in state.get("history", [])
                         if row.get("round_id") == requested_round), None)
        if previous:
            return jsonify(ok=True, multiplier=previous["multiplier"], payout=previous["payout"],
                           balance=db.get_balance(uid), pool=db.get_rocket_pool())
        return jsonify(ok=False, error="This round has ended."), 409
    bet = state.get("bets", {}).get(key)
    if bet and bet.get("status") == "CASHED_OUT":
        return jsonify(ok=True, multiplier=bet["multiplier"], payout=bet["payout"],
                       balance=db.get_balance(uid), pool=db.get_rocket_pool())
    if state.get("phase") != "RUNNING": return jsonify({"ok": False, "error": "Cashout is not available"}), 409
    if not bet or bet.get("status") != "ACTIVE": return jsonify({"ok": False, "error": "No active bet"}), 409
    multiplier = round(1.0 + max(0.0, now - float(state.get("started_at", now))) * 0.22, 2)
    try:
        paid = db.pay_rocket_cashout(uid, state, multiplier)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 409
    if not paid:
        return jsonify(ok=False, error="Pool cannot cover this payout"), 409
    return jsonify(ok=True, multiplier=paid["multiplier"], payout=paid["payout"],
                   balance=db.get_balance(uid), pool=db.get_rocket_pool())


# ── Guess PvP: separate game, shared bot wallet ───────────────────────────────
@app.route("/pvp")
@login_required
def pvp():
    return render_template("pvp.html", user=current_user())


def _pvp_failure_status(result):
    error = str(result.get("error", ""))
    if result.get("transient") or "MongoDB transaction failed" in error or "require MongoDB transaction support" in error:
        return 503
    if any(marker in error.lower() for marker in ("round changed", "cutoff", "not accepting", "already used", "concurrently")):
        return 409
    if "insufficient" in error.lower() or "wallet not found" in error.lower():
        return 400
    return 400


@app.route("/api/pvp/state")
@api_login_required
def api_pvp_state():
    db = get_db()
    uid = session["user_id"]
    current = pvp_game.state(db, uid)
    if not current.get("ok"):
        return jsonify(current), 503
    try:
        balance = int(db.get_balance(uid))
    except Exception:
        return jsonify(ok=False, error="The shared wallet is temporarily unavailable"), 503

    round_data = current.get("round")
    if round_data:
        pot = int(round_data.get("pot_cents", 0))
        player_rows = []
        for entry in round_data.get("entries", []):
            stake = int(entry.get("stake_cents", 0))
            player_rows.append({"name": entry.get("name") or "Player",
                                "amount_cents": stake,
                                "chance": (stake * 100.0 / pot) if pot > 0 else 0.0})
        round_data = {**round_data, "id": round_data.get("round_id"),
                      "ends_at": round_data.get("cutoff_at"), "pot": pot,
                      "players": player_rows,
                      "my_chance": (int(round_data.get("my_stake_cents", 0)) * 100.0 / pot) if pot > 0 else 0.0}

    payload = {
        "ok": True, "balance": balance, "server_now": time.time(), "round": round_data,
        "verification": ({"commitment": round_data.get("commitment"),
                          "algorithm": round_data.get("algorithm")} if round_data else None),
    }
    # History proofs and a 1,000-round leaderboard are intentionally opt-in;
    # the live client fetches them infrequently instead of on every state poll.
    if request.args.get("include_meta") == "1":
        recent = pvp_game.history(db, 10)
        leaderboard = pvp_game.leaders(db, 10)
        payload["history"] = recent.get("history", []) if recent.get("ok") else []
        payload["leaders"] = [
            {"name": row.get("name", "Player"), "wins": row.get("wins", 0),
             "winnings_cents": row.get("payout_cents", 0)}
            for row in leaderboard.get("leaders", [])
        ] if leaderboard.get("ok") else []
    return jsonify(payload)


@app.route("/api/pvp/tick", methods=["POST"])
@api_login_required
def api_pvp_tick():
    result = pvp_game.tick(get_db(), session["user_id"])
    if not result.get("ok"):
        return jsonify(result), _pvp_failure_status(result)
    raw_settlement = result.get("settlement")
    settlement = None
    if isinstance(raw_settlement, dict):
        players = []
        for player in raw_settlement.get("players", []):
            if not isinstance(player, dict):
                continue
            player_ref = str(player.get("player_ref", ""))
            amount = player.get("amount_cents")
            if (re.fullmatch(r"[0-9a-f]{24}", player_ref)
                    and isinstance(amount, int) and not isinstance(amount, bool)
                    and amount > 0):
                players.append({"player_ref": player_ref, "amount_cents": amount})
        settlement = {
            "round_id": str(raw_settlement.get("round_id", "")),
            "status": raw_settlement.get("status") if raw_settlement.get("status") in ("SETTLED", "REFUNDED") else "",
            "pot_cents": int(raw_settlement.get("pot_cents", 0)),
            "winner_name": str(raw_settlement.get("winner_name") or ""),
            "winner_ref": str(raw_settlement.get("winner_ref") or ""),
            "settled_at": float(raw_settlement.get("settled_at", 0)),
            "players": players,
        }
    return jsonify(ok=True, advanced=bool(result.get("advanced")),
                   created=bool(result.get("created")),
                   spin_started=bool(result.get("spin_started")), settlement=settlement)


@app.route("/api/pvp/join", methods=["POST"])
@api_login_required
def api_pvp_join():
    data = request.get_json(silent=True) or {}
    try:
        amount = Decimal(str(data.get("amount")))
        cents_value = amount * 100
        if (not amount.is_finite() or cents_value != cents_value.to_integral_value()
                or cents_value < 1 or cents_value > pvp_game.MAX_CENTS):
            raise InvalidOperation
        amount_cents = int(cents_value)
    except (InvalidOperation, TypeError, ValueError, ArithmeticError):
        return jsonify(ok=False, error="Enter a valid bet of at least $0.01 with no more than two decimal places."), 400

    uid = session["user_id"]
    user = current_user() or {}
    display_name = user.get("first_name") or user.get("username") or "Player"
    result = pvp_game.bet(get_db(), uid, display_name, amount_cents,
                          data.get("request_id"), data.get("round_id"), data.get("client_seed"))
    if not result.get("ok"):
        return jsonify(result), _pvp_failure_status(result)
    return jsonify(ok=True, message="Bet accepted. The full pot has no fee.",
                   replayed=bool(result.get("replayed")), receipt=result.get("receipt"),
                   balance=int(get_db().get_balance(uid)))

@app.route("/api/admin/rocket/show", methods=["POST"])
def api_admin_rocket_show():
    if not is_owner(): return jsonify({"ok": False, "error": "Unauthorized"}), 403
    show = bool((request.get_json(silent=True) or {}).get("show", False)); get_db().set_rocket_show(show)
    return jsonify({"ok": True, "show": show})

# ── Card Update: owned card → target card roulette ────────────────────────────


def _card_update_allowed():
    return bool(get_db().get_card_update_show())


def _card_update_chance(target: dict, source: dict | None = None) -> float | None:
    """Return the configured chance for one exact source-to-target transition."""
    target_rarity = str((target or {}).get("rarity", ""))
    source_rarity = str((source or {}).get("rarity", ""))
    return CARD_UPDATE_CHANCES.get(source_rarity, {}).get(target_rarity)


def _clean_card(char: dict) -> dict:
    card = dict(char or {})
    card.pop("_id", None)
    return card


def _card_update_limit_error(usage: dict) -> str | None:
    if usage.get("daily_used", 0) >= usage.get("daily_limit", 2):
        return f"Daily Card Update limit reached ({usage.get('daily_limit', 2)}/day). Try again tomorrow."
    if usage.get("monthly_used", 0) >= usage.get("monthly_limit", 30):
        return f"Monthly Card Update limit reached ({usage.get('monthly_limit', 30)}/month)."
    return None


def _card_update_payload(char: dict) -> dict:
    card = _clean_card(char)
    card.update(_format_char_media(card))
    return {
        "id": str(card.get("id", "")),
        "name": str(card.get("name", "Unknown card")),
        "anime": str(card.get("anime", "")),
        "rarity": str(card.get("rarity", "")),
        "char_img": card.get("char_img", ""),
        "char_video": card.get("char_video", ""),
    }


def _resolve_card_update(db, uid, source_id: str, target_id: str):
    source = next((c for c in db.get_harem(uid)
                   if str(c.get("id")) == str(source_id)), None)
    if not source:
        return None, None, "The source card is not in your harem"
    if RARITY_VALUE.get(str(source.get("rarity", "")), 0) < RARITY_VALUE.get("🟡 Legend", 4):
        return None, None, "Card Update requires a Legend or higher source card"
    target = db.get_char_by_id(target_id)
    if not target:
        return None, None, f"Target card ID #{target_id} was not found"
    if str(source.get("id")) == str(target.get("id")):
        return None, None, "Source and target card IDs must be different"
    source_rarity = str(source.get("rarity", ""))
    target_rarity = str(target.get("rarity", ""))
    if target_rarity not in CARD_UPDATE_CHANCES.get(source_rarity, {}):
        return None, None, f"{source_rarity} → {target_rarity} is not an available Card Update transition"
    return source, _clean_card(target), None


@app.route("/api/card-update/preview", methods=["POST"])
@api_login_required
def api_card_update_preview():
    if not _card_update_allowed():
        return jsonify({"ok": False, "error": "Card Update is disabled"}), 404
    db = get_db()
    data = request.get_json(silent=True) or {}
    source_id = str(data.get("source_id", "")).strip()
    target_id = str(data.get("target_id", "")).strip()
    if not source_id or not target_id:
        return jsonify({"ok": False, "error": "Enter both source and target card IDs"}), 400
    uid = session["user_id"]
    source, target, error = _resolve_card_update(db, uid, source_id, target_id)
    if error:
        return jsonify({"ok": False, "error": error}), 400
    usage = db.get_card_update_usage(uid)
    chance = _card_update_chance(target, source)
    return jsonify({"ok": True, "chance": chance,
                    "source": _card_update_payload(source),
                    "target": _card_update_payload(target),
                    "usage": usage, "owner_bypass": is_owner()})


@app.route("/api/card-update/spin", methods=["POST"])
@api_login_required
def api_card_update_spin():
    if not _card_update_allowed():
        return jsonify({"ok": False, "error": "Card Update is disabled"}), 404
    db = get_db()
    data = request.get_json(silent=True) or {}
    source_id = str(data.get("source_id", "")).strip()
    target_id = str(data.get("target_id", "")).strip()
    if not source_id or not target_id:
        return jsonify({"ok": False, "error": "Enter both source and target card IDs"}), 400
    uid = session["user_id"]
    source, target, error = _resolve_card_update(db, uid, source_id, target_id)
    if error:
        return jsonify({"ok": False, "error": error}), 400

    owner_bypass = is_owner()
    usage = db.get_card_update_usage(uid)
    reserved = False
    universal_quota_claimed = False
    if not owner_bypass:
        reserved, usage = db.consume_card_update(uid)
        if not reserved:
            return jsonify({"ok": False, "error": _card_update_limit_error(usage),
                            "usage": usage}), 429

    # Universal is also subject to the admin-managed daily rarity allowance.
    # Reserve a finite slot before the random roll; failed/lost attempts return
    # the slot so only an actual Universal result increments Used.
    if target.get("rarity") == UNIVERSAL_RARITY and not owner_bypass:
        quota = db.get_daily_rarity_quota()
        universal_limit = quota["limits"].get(UNIVERSAL_RARITY, 0)
        if not db.claim_daily_rarity(UNIVERSAL_RARITY):
            if reserved:
                usage = db.refund_card_update(uid)
            return jsonify({"ok": False,
                            "error": "Universal is locked or today’s Universal limit has been reached.",
                            "usage": usage,
                            "rarity_quota": db.get_daily_rarity_quota()}), 429
        universal_quota_claimed = universal_limit != DAILY_RARITY_UNLIMITED

    chance = _card_update_chance(target, source)
    won = random.random() < chance
    try:
        if won:
            changed = db.replace_char(uid, source_id, target)
            if not changed:
                if universal_quota_claimed:
                    db.release_daily_rarity(UNIVERSAL_RARITY)
                if reserved:
                    usage = db.refund_card_update(uid)
                return jsonify({"ok": False, "error": "The source card changed — no card was removed. Refresh and try again.",
                                "usage": usage,
                                "rarity_quota": db.get_daily_rarity_quota()}), 409
            message = f"🎉 Update success! {target.get('name', 'Target card')} was added to your harem."
        else:
            removed = db.remove_char(uid, source_id)
            if universal_quota_claimed:
                db.release_daily_rarity(UNIVERSAL_RARITY)
            if not removed:
                if reserved:
                    usage = db.refund_card_update(uid)
                return jsonify({"ok": False, "error": "The source card changed — no card was removed. Refresh and try again.",
                                "usage": usage,
                                "rarity_quota": db.get_daily_rarity_quota()}), 409
            message = f"💨 Update failed. {source.get('name', 'The source card')} disappeared."
    except Exception:
        app.logger.exception("Card Update mutation failed for user %s", uid)
        if universal_quota_claimed:
            try:
                db.release_daily_rarity(UNIVERSAL_RARITY)
            except Exception:
                app.logger.exception("Universal rarity quota refund failed for user %s", uid)
        if reserved:
            try:
                usage = db.refund_card_update(uid)
            except Exception:
                app.logger.exception("Card Update usage refund failed for user %s", uid)
        return jsonify({"ok": False, "error": "Update could not be completed — no card was intentionally changed. Please try again.",
                        "usage": usage,
                        "rarity_quota": db.get_daily_rarity_quota()}), 500

    try:
        db.log_transaction("card_update", uid, uid, 0, {
            "source_card": _clean_card(source),
            "target_card": target,
            "won": won,
            "chance": chance,
        })
    except Exception:
        pass
    return jsonify({"ok": True, "won": won,
                    "winner_idx": 0 if won else 1,
                    "chance": chance,
                    "source": _card_update_payload(source),
                    "target": _card_update_payload(target),
                    "message": message,
                    "usage": db.get_card_update_usage(uid),
                    "rarity_quota": db.get_daily_rarity_quota(),
                    "owner_bypass": owner_bypass})


@app.route("/api/admin/card-update/show", methods=["POST"])
def api_admin_card_update_show():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    show = bool((request.get_json(silent=True) or {}).get("show", False))
    get_db().set_card_update_show(show)
    return jsonify({"ok": True, "show": show})


@app.route("/api/admin/daily-rarity", methods=["GET", "POST"])
def api_admin_daily_rarity():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    db = get_db()
    if request.method == "GET":
        return jsonify({"ok": True, **db.get_daily_rarity_quota()})
    data = request.get_json(silent=True) or {}
    limits = data.get("limits")
    if not isinstance(limits, dict):
        return jsonify({"ok": False, "error": "Daily rarity limits are required"}), 400
    for rarity in DAILY_RARITY_KEYS:
        try:
            value = int(limits.get(rarity, DAILY_RARITY_UNLIMITED))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": f"Invalid limit for {rarity}"}), 400
        if value < 0 or value > DAILY_RARITY_UNLIMITED:
            return jsonify({"ok": False, "error": f"Limit for {rarity} must be between 0 and 999"}), 400
    return jsonify({"ok": True, **db.set_daily_rarity_limits(limits)})


@app.route("/api/internal/rarity-gate", methods=["POST"])
def api_internal_rarity_gate():
    """Atomically approve one rare-card spawn for a trusted bot/background caller."""
    if not _check_api_key():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    rarity = str((request.get_json(silent=True) or {}).get("rarity", "")).strip()
    if rarity not in DAILY_RARITY_KEYS:
        return jsonify({"ok": False, "error": "Unsupported rare rarity"}), 400
    db = get_db()
    allowed = db.claim_daily_rarity(rarity)
    status = db.get_daily_rarity_quota()
    return jsonify({"ok": True, "allowed": allowed, "rarity": rarity,
                    "limit": status["limits"].get(rarity, 0),
                    "used": status["used"].get(rarity, 0),
                    "date": status["date"]})


# ── Spin Wheel: public ────────────────────────────────────────────────────────

@app.route("/api/wheel/prizes")
def api_wheel_prizes():
    db = get_db()
    return jsonify({"ok": True, "prizes": db.get_wheel_prizes(), "show": db.get_wheel_show()})


@app.route("/api/wheel/spin", methods=["POST"])
@api_login_required
def api_wheel_spin():
    db = get_db()
    if not db.get_wheel_show():
        return jsonify({"ok": False, "error": "Wheel is not available"})
    data      = request.get_json(force=True) or {}
    code_text = str(data.get("code", "")).strip()
    if not code_text:
        return jsonify({"ok": False, "error": "Enter a secret code"})
    prizes = db.get_wheel_prizes()
    if not prizes:
        return jsonify({"ok": False, "error": "No prizes configured yet"})
    code, err = db.use_redeem_code(code_text, session["user_id"])
    if err:
        return jsonify(ok=False, error=err), 409
    prize, winner_idx = _pick_prize(prizes)
    uid     = session["user_id"]
    message = ""
    ptype   = prize.get("type", "")
    if ptype == "coins":
        try:
            amount = int(round(float(prize.get("value", 0)) * 100))
        except Exception:
            amount = 0
        if amount > 0:
            db.add_coins(uid, amount)
        message = f"🎉 You won {prize.get('label', usd(amount))}! Added to your wallet."
    elif ptype == "char":
        char_id = str(prize.get("value", "")).strip()
        char    = db.get_char_by_id(char_id) if char_id else None
        if char:
            db.add_char(uid, char)
            message = f"🎉 You won {char.get('name', 'a character')}! Added to your harem."
        else:
            message = f"🎉 You won character ID #{char_id}! Contact admin to claim."
    elif ptype == "thanks":
        msg_val = str(prize.get("value", "")).strip()
        message = f"🙏 {msg_val}" if msg_val else "🙏 Thank You for spinning!"
    else:
        message = f"🎉 You won: {prize.get('label', '?')}!"
    return jsonify({"ok": True, "prize": prize, "winner_idx": winner_idx, "message": message})


# ── Spin Wheel: admin ─────────────────────────────────────────────────────────

@app.route("/api/admin/wheel/prizes", methods=["GET"])
def api_admin_get_prizes():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    db = get_db()
    return jsonify({"ok": True, "prizes": db.get_wheel_prizes(), "show": db.get_wheel_show()})


@app.route("/api/admin/wheel/prizes", methods=["POST"])
def api_admin_save_prizes():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    data   = request.get_json(force=True) or {}
    prizes = data.get("prizes", [])
    get_db().save_wheel_prizes(prizes)
    return jsonify({"ok": True})


@app.route("/api/admin/wheel/show", methods=["POST"])
def api_admin_wheel_show():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    data = request.get_json(force=True) or {}
    show = bool(data.get("show", False))
    get_db().set_wheel_show(show)
    return jsonify({"ok": True, "show": show})


@app.route("/api/admin/wheel/codes")
def api_admin_get_codes():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    codes = get_db().get_redeem_codes()
    for c in codes:
        c.pop("_id", None)
    return jsonify({"ok": True, "codes": codes})


@app.route("/api/admin/wheel/codes", methods=["POST"])
def api_admin_add_code():
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    data  = request.get_json(force=True) or {}
    code  = str(data.get("code", "")).strip().upper()
    try:
        limit = int(data.get("limit", 0))
    except Exception:
        limit = 0
    if not code:
        return jsonify({"ok": False, "error": "Code text is required"})
    cid = get_db().add_redeem_code(code, limit)
    return jsonify({"ok": True, "id": cid, "code": code, "limit": limit, "uses": 0})


@app.route("/api/admin/wheel/codes/<code_id>/delete", methods=["POST"])
def api_admin_delete_code(code_id):
    if not is_owner():
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    get_db().delete_redeem_code(code_id)
    return jsonify({"ok": True})


@app.errorhandler(HTTPException)
def http_error(error):
    if request.path.startswith(("/api/", "/auth/", "/admin/")):
        return jsonify(ok=False, error=error.description), error.code
    return render_template("error.html", user=current_user(), status=error.code,
                           message=error.description), error.code


@app.context_processor
def upload_limits():
    return {"logo_upload_mb": MAX_LOGO_UPLOAD_BYTES // (1024 * 1024),
            "welcome_upload_mb": MAX_WELCOME_UPLOAD_BYTES // (1024 * 1024),
            "welcome_max_slides": MAX_WELCOME_SLIDES,
            "ad_upload_mb": MAX_AD_MEDIA_BYTES // (1024 * 1024)}


# ── deployment health check ───────────────────────────────────────────────────
@app.route("/healthz")
def healthz():
    """Return a credential-free liveness response for Render and monitors."""
    return jsonify({"status": "ok"})


# ── run ───────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    port  = int(os.environ.get("WEB_PORT", os.environ.get("PORT", "5000")))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    print(f"🌸 Waifu Market running → http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, debug=debug, use_reloader=False)
