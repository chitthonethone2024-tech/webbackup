"""
web/config_store.py — Runtime configuration store for the web app.
Priority: environment variables > MongoDB when MONGO_URI is set > local JSON.
"""
from __future__ import annotations
from copy import deepcopy
import json
import logging
import os
from pathlib import Path
from threading import Lock
import time

from flask import g, has_request_context
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError, PyMongoError

_CONFIG_FILE = Path("data/config.json")
_cache: dict | None = None
_mongo_client = None
_mongo_lock = Lock()
_remote_cache: dict | None = None
_remote_cache_at = 0.0
_REMOTE_CACHE_TTL_SECONDS = 15.0
_remote_cache_lock = Lock()
_remote_fetch_lock = Lock()
_BOOTSTRAP_KEYS = {"MONGO_URI", "DB_NAME", "SESSION_SECRET"}
_REMOTE_ENV_ONLY_KEYS = {"MONGO_URI", "SESSION_SECRET"}
_REMOTE_OVERRIDES_ENV_KEYS = {"EVENT_CONFIG"}


def is_serverless() -> bool:
    return os.environ.get("VERCEL") == "1"


def _uses_remote_store() -> bool:
    return is_serverless() or bool(os.environ.get("MONGO_URI", "").strip())


def _protected_config_keys() -> set[str]:
    # Vercel keeps all bootstrap config environment-only; other hosts may
    # retain DB_NAME from their existing saved runtime settings.
    return _BOOTSTRAP_KEYS if is_serverless() else _REMOTE_ENV_ONLY_KEYS


def _collection():
    """Bootstrap directly from env, avoiding config/DB import recursion."""
    global _mongo_client
    uri = os.environ.get("MONGO_URI", "").strip()
    if not uri:
        raise RuntimeError("Set MONGO_URI in the host environment to use shared configuration.")
    with _mongo_lock:
        if _mongo_client is None:
            _mongo_client = MongoClient(uri, serverSelectionTimeoutMS=5000,
                                        connectTimeoutMS=5000, socketTimeoutMS=30000,
                                        maxPoolSize=10)
    return _mongo_client[os.environ.get("DB_NAME", "").strip() or "waifu_bot"]["bot_settings"]


def _read_remote_values() -> dict:
    collection = _collection()
    doc = collection.find_one({"_id": "web_config"})
    if doc is None:
        # One-time migration for deployments that previously wrote settings
        # to an instance-local config.json file (e.g. Railway/Render).
        legacy = {key: value for key, value in _local_load().items()
                  if key not in _protected_config_keys()}
        if legacy:
            try:
                collection.update_one(
                    {"_id": "web_config"},
                    {"$setOnInsert": {"values": legacy}},
                    upsert=True,
                )
            except DuplicateKeyError:
                # Another instance won the first-write race; read its document.
                pass
            doc = collection.find_one({"_id": "web_config"})
    else:
        legacy = {key: value for key, value in _local_load().items()
                  if key not in _protected_config_keys()}
    if legacy and doc:
        # Preserve already-shared values; atomically fill only missing keys.
        remote_values = doc.get("values", {})
        if not isinstance(remote_values, dict):
            remote_values = {}
        for key, value in legacy.items():
            if key not in remote_values:
                collection.update_one(
                    {"_id": "web_config", f"values.{key}": {"$exists": False}},
                    {"$set": {f"values.{key}": value}},
                )
        if any(key not in remote_values for key in legacy):
            doc = collection.find_one({"_id": "web_config"}) or doc
    doc = doc or {}
    values = doc.get("values", {})
    return values if isinstance(values, dict) else {}


def _remote_cache_snapshot() -> tuple[dict | None, bool]:
    with _remote_cache_lock:
        if _remote_cache is None:
            return None, False
        values = deepcopy(_remote_cache)
        fresh = time.monotonic() - _remote_cache_at < _REMOTE_CACHE_TTL_SECONDS
    return values, fresh


def _remote_cache_store(values: dict) -> None:
    global _remote_cache, _remote_cache_at
    with _remote_cache_lock:
        _remote_cache = deepcopy(values)
        _remote_cache_at = time.monotonic()


def _request_config(values: dict) -> dict:
    if has_request_context():
        g.web_config = values
    return values


def _remote_load() -> dict:
    # Cache per worker, not only per request; saves are invalidated by reload().
    if has_request_context() and hasattr(g, "web_config"):
        return g.web_config
    cached, fresh = _remote_cache_snapshot()
    if fresh:
        return _request_config(cached or {})

    # Coalesce cold/expired-cache reads. Concurrent requests use stale data
    # instead of opening additional MongoDB reads while one refresh is in flight.
    if not _remote_fetch_lock.acquire(blocking=False):
        return _request_config(cached if cached is not None else deepcopy(_local_load()))
    try:
        cached, fresh = _remote_cache_snapshot()
        if fresh:
            return _request_config(cached or {})
        try:
            values = _read_remote_values()
        except PyMongoError as error:
            logging.getLogger(__name__).warning(
                "Shared Mongo config read failed; serving cached/local config: %s",
                type(error).__name__,
            )
            values = cached if cached is not None else deepcopy(_local_load())
        _remote_cache_store(values)
        return _request_config(values)
    finally:
        _remote_fetch_lock.release()


def _local_load() -> dict:
    global _cache
    if _cache is None:
        try:
            if _CONFIG_FILE.exists():
                _cache = json.loads(_CONFIG_FILE.read_text())
            else:
                _cache = {}
        except Exception:
            _cache = {}
    return _cache


def _load() -> dict:
    return _remote_load() if _uses_remote_store() else _local_load()


def get(key: str, default: str = "") -> str:
    """Prefer env values except where a saved shared Event config exists."""
    val = os.environ.get(key, "").strip()
    if val and not (key in _REMOTE_OVERRIDES_ENV_KEYS and _uses_remote_store()):
        return val
    if is_serverless() and key in _BOOTSTRAP_KEYS:
        return default
    if _uses_remote_store() and key in _REMOTE_ENV_ONLY_KEYS:
        return default
    stored = _load().get(key)
    if key in _REMOTE_OVERRIDES_ENV_KEYS and _uses_remote_store():
        if stored is not None:
            return str(stored).strip()
        if val:
            return val
    return str(default if stored is None else stored).strip()


def get_int(key: str, default: int = 0) -> int:
    try:
        return int(get(key, str(default)))
    except (ValueError, TypeError):
        return default


def save(data: dict) -> None:
    """Persist settings to shared MongoDB when configured, else local JSON."""
    global _cache
    if _uses_remote_store():
        protected_keys = _protected_config_keys()
        updates = {f"values.{k}": v for k, v in data.items()
                   if v is not None and k not in protected_keys}
        if updates:
            _collection().update_one({"_id": "web_config"}, {"$set": updates}, upsert=True)
        reload()
        return
    _CONFIG_FILE.parent.mkdir(exist_ok=True)
    current = _load().copy()
    current.update({k: v for k, v in data.items() if v is not None})
    _CONFIG_FILE.write_text(json.dumps(current, indent=2))
    _cache = current


def reload() -> None:
    """Invalidate local, shared, and request-scoped config caches."""
    global _cache, _remote_cache, _remote_cache_at
    _cache = None
    with _remote_cache_lock:
        _remote_cache = None
        _remote_cache_at = 0.0
    if has_request_context():
        g.pop("web_config", None)


def is_configured() -> bool:
    """Return True if minimum required config is present.
    Only requires MONGO_URI — BOT_TOKEN/OWNER_ID come from env secrets.
    """
    return bool(get("MONGO_URI"))


def all_config() -> dict:
    """Return all config values for the admin settings page."""
    adsgram_block_id = get("ADSGRAM_BLOCK_ID", "").strip()
    if not adsgram_block_id or adsgram_block_id == "int-58306":
        adsgram_block_id = "int-58469"
    return {
        "SITE_TITLE":      get("SITE_TITLE", "WAIFU."),
        "SITE_SUBTITLE":   get("SITE_SUBTITLE", "TELEGRAM CATCH BOT"),
        "BOT_USERNAME":    get("BOT_USERNAME"),
        "OWNER_ID":        get("OWNER_ID"),
        "DB_NAME":         get("DB_NAME", "waifu_bot"),
        "BOT_API_URL":     get("BOT_API_URL"),
        "BOT_API_KEY":     "",           # never expose key in plaintext
        "BOT_API_KEY_SET": bool(get("BOT_API_KEY")),
        "MARKET_URL":      get("MARKET_URL"),
        "SUPPORT_CHAT":    get("SUPPORT_CHAT"),
        "UPDATE_CHAT":     get("UPDATE_CHAT"),
        "AD_BANNER_URL":   get("AD_BANNER_URL"),
        "AD_BANNER_LINK":  get("AD_BANNER_LINK"),
        "ADSGRAM_BLOCK_ID": adsgram_block_id,
        "ADSGRAM_ENABLED": get("ADSGRAM_ENABLED", "1") != "0",
        "BRAND_ANIMATION": get("BRAND_ANIMATION", "random"),
    }
