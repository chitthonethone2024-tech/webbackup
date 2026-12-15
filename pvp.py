"""Original, transaction-backed Guess PvP roulette.

This module deliberately does not modify ``db.py`` or any route/UI code. The
parent application must pass a MongoWebDB-compatible object and the already
validated integer uid from its authenticated session. Never pass a request-body
user id. All money amounts are integer cents and are escrowed by debiting the
existing ``users.coins`` wallet in the same Mongo transaction as the round,
receipt and audit writes.

MongoDB must be a replica set or sharded cluster with transaction support. No
fallback to LocalWebDB, process-local locks, or non-transactional money writes
is permitted. Reads (``state``, ``history``, ``leaders``) are side-effect free;
``tick`` is a bounded, explicit POST-side operation. There is no scheduler, so
an overdue round is finalized by the next authenticated ``tick`` or ``bet``.

Fairness is commit/reveal, not a claim of trustless fairness: the secret is
cryptographically random and committed before bets, then revealed only in the
atomic settlement archive. Every accepted entry's public client seed and nonce
are mixed into a deterministic HMAC transcript. Players should use random,
non-sensitive seeds; they are revealed after settlement.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import time
import unicodedata
import uuid
from collections import defaultdict
from typing import Any, Callable


ROUND_COLLECTION = "pvp_rounds"
BET_COLLECTION = "pvp_bet_receipts"
AUDIT_COLLECTION = "pvp_audit"
CURRENT_ID = "current"
ALGORITHM = "guess-pvp-hmac-sha256-v1"

MIN_BET_CENTS = 1
# Stay within BSON signed-int64 and common JS-safe integer boundaries.
MAX_CENTS = (1 << 53) - 1
MAX_ENTRIES = 256
MAX_PARTICIPANTS = 200
MAX_HISTORY = 100
LEADERBOARD_ROUNDS = 1000
SINGLE_PLAYER_WAIT_SECONDS = 60 * 60
MULTIPLAYER_WAIT_SECONDS = 60
SPIN_DURATION_SECONDS = 4.1
EXTENSION_WINDOW_SECONDS = 15
MAX_CLIENT_SEED_BYTES = 128
MAX_REQUEST_ID_LENGTH = 128
MAX_NAME_LENGTH = 64


class PvPError(Exception):
    """Expected, safe-to-return PvP failure."""


def _mongo(db: Any) -> tuple[Any, Any, Any, Any, Any]:
    """Return Mongo client and PvP collections or fail closed."""
    client = getattr(db, "_client", None)
    users = getattr(db, "_users", None)
    database = getattr(users, "database", None) if users is not None else None
    if client is None or users is None or database is None or not callable(getattr(client, "start_session", None)):
        raise PvPError("PvP money operations require MongoDB transaction support")
    return client, users, database[ROUND_COLLECTION], database[BET_COLLECTION], database[AUDIT_COLLECTION]


def _uid(value: Any) -> int:
    # The route must supply session['user_id']; coercion only accommodates a
    # digit-string session value, not an arbitrary username or request payload.
    if isinstance(value, bool) or not (isinstance(value, int) or (isinstance(value, str) and value.isascii() and value.isdigit())):
        raise PvPError("Invalid authenticated user")
    try:
        result = int(value)
    except (ValueError, OverflowError):
        raise PvPError("Invalid authenticated user") from None
    if not 0 < result < (1 << 63):
        raise PvPError("Invalid authenticated user")
    return result


def _positive_int(value: Any, label: str, maximum: int = MAX_CENTS) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > maximum:
        raise PvPError(f"{label} must be an integer from 1 to {maximum}")
    return value


def _clean_request_id(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_REQUEST_ID_LENGTH:
        raise PvPError("request_id must contain 1 to 128 characters")
    if not value.isascii() or not re.fullmatch(r"[A-Za-z0-9._~-]+", value):
        raise PvPError("request_id may use ASCII letters, digits, dot, underscore, tilde, and hyphen")
    return value


def _clean_seed(value: Any) -> str:
    if not isinstance(value, str):
        raise PvPError("client_seed must be text")
    seed = unicodedata.normalize("NFC", value)
    if not seed or len(seed.encode("utf-8")) > MAX_CLIENT_SEED_BYTES:
        raise PvPError("client_seed must contain 1 to 128 UTF-8 bytes")
    return seed


def _clean_name(value: Any) -> str:
    if not isinstance(value, str):
        value = "Player"
    name = " ".join(value.split())[:MAX_NAME_LENGTH]
    return name or "Player"


def _round_secret() -> str:
    return secrets.token_hex(32)


def _new_round(now: float, secret_hex: str | None = None) -> dict[str, Any]:
    secret = secret_hex or _round_secret()
    return {
        "_id": CURRENT_ID,
        "round_id": uuid.uuid4().hex,
        "version": 0,
        "phase": "OPEN",
        "created_at": float(now),
        "cutoff_at": None,
        "entries": [],
        "participant_count": 0,
        "escrow_cents": 0,
        "next_nonce": 0,
        "secret_hex": secret,
        "commitment": hashlib.sha256(bytes.fromhex(secret)).hexdigest(),
    }


def _payload(uid: int, round_id: str, request_id: str, amount: int, seed: str) -> bytes:
    normalized = {"v": 1, "uid": uid, "round_id": round_id,
                  "request_id": request_id, "amount_cents": amount,
                  "client_seed": seed}
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _receipt_id(uid: int, request_id: str) -> str:
    return hashlib.sha256(f"{uid}:{request_id}".encode("utf-8")).hexdigest()


def _request_signature(secret_hex: str, payload: bytes) -> str:
    return hmac.new(bytes.fromhex(secret_hex), b"guess-pvp/request/v1\0" + payload,
                    hashlib.sha256).hexdigest()


def _player_ref(round_id: str, uid: int) -> str:
    """Round-scoped pseudonym used in public proofs instead of raw account ids."""
    return hashlib.sha256(f"guess-pvp/player/v1\0{round_id}\0{uid}".encode()).hexdigest()[:24]


def _integer_balance_filter(uid: int, minimum: int, maximum_after: int) -> dict[str, Any]:
    # $expr prevents numeric strings/floats from participating and prevents
    # signed integer overflow on both debit and credit. The update still uses
    # a conditional atomic $inc, never a read-then-write wallet mutation.
    return {
        "id": uid,
        "coins": {"$gte": minimum},
        "$expr": {"$and": [
            {"$in": [{"$type": "$coins"}, ["int", "long"]]},
            {"$lte": ["$coins", maximum_after]},
        ]},
    }


def _debit(users: Any, uid: int, amount: int, session: Any) -> None:
    result = users.update_one(
        _integer_balance_filter(uid, amount, MAX_CENTS),
        {"$inc": {"coins": -amount}}, session=session)
    if not result.modified_count:
        user = users.find_one({"id": uid}, {"_id": 0, "coins": 1}, session=session)
        if not user:
            raise PvPError("Wallet not found")
        raise PvPError("Insufficient or invalid integer-cent balance")


def _credit(users: Any, uid: int, amount: int, session: Any) -> None:
    if amount < 0 or amount > MAX_CENTS:
        raise PvPError("Payout exceeds the supported wallet limit")
    result = users.update_one(
        _integer_balance_filter(uid, 0, MAX_CENTS - amount),
        {"$inc": {"coins": amount}}, session=session)
    if not result.modified_count:
        raise PvPError("Winner wallet is unavailable or exceeds the supported balance limit")


def _transact(db: Any, callback: Callable[[Any, Any, Any, Any], Any]) -> Any:
    client, users, rounds, bets, audit = _mongo(db)
    from pymongo.read_concern import ReadConcern
    from pymongo.write_concern import WriteConcern
    with client.start_session() as session:
        return session.with_transaction(
            lambda active: callback(active, users, rounds, bets, audit),
            read_concern=ReadConcern("snapshot"),
            write_concern=WriteConcern("majority"),
        )


def _replace_current(rounds: Any, old: dict[str, Any], new: dict[str, Any], session: Any) -> None:
    result = rounds.replace_one(
        {"_id": CURRENT_ID, "round_id": old["round_id"], "version": old["version"]},
        new, session=session)
    if not result.modified_count:
        # Concurrent transactions on this singleton must conflict/retry; never
        # let an unguarded stale writer replace a newer round.
        raise PvPError("Round changed concurrently; retry the request")


def _entry_transcript(entries: list[dict[str, Any]], round_id: str) -> bytes:
    compact = [{"player_ref": _player_ref(round_id, int(e["uid"])),
                "amount_cents": int(e["amount_cents"]),
                "client_seed": e["client_seed"], "nonce": int(e["nonce"])}
               for e in entries]
    return json.dumps(compact, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _draw(secret_hex: str, round_id: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Return deterministic, stake-weighted selection and verifiable transcript.

    One ticket is one cent of stake. Rejection sampling avoids modulo bias.
    The HMAC transcript includes every accepted entry's client seed and nonce.
    """
    if not entries or len(entries) > MAX_ENTRIES:
        raise PvPError("Invalid draw entries")
    pot = 0
    for entry in entries:
        amount = _positive_int(entry.get("amount_cents"), "amount_cents")
        pot += amount
        if pot > MAX_CENTS:
            raise PvPError("Round pot exceeds the supported limit")
    secret = bytes.fromhex(secret_hex)
    transcript = _entry_transcript(entries, round_id)
    transcript_hash = hashlib.sha256(transcript).hexdigest()
    domain = b"guess-pvp/draw/v1\0" + round_id.encode("ascii") + b"\0" + bytes.fromhex(transcript_hash)
    ceiling = (1 << 256) - ((1 << 256) % pot)
    counter = 0
    while True:
        block = hmac.new(secret, domain + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        candidate = int.from_bytes(block, "big")
        if candidate < ceiling:
            ticket = candidate % pot
            break
        counter += 1
        if counter >= (1 << 32):
            raise PvPError("Draw rejection limit reached")
    cursor = 0
    winning_entry = None
    for entry in entries:
        cursor += int(entry["amount_cents"])
        if ticket < cursor:
            winning_entry = entry
            break
    if winning_entry is None:
        raise PvPError("Draw transcript is inconsistent")
    return {"pot_cents": pot, "transcript_sha256": transcript_hash,
            "draw_hmac": block.hex(), "rejection_counter": counter,
            "winning_ticket": ticket,
            "winner_ref": _player_ref(round_id, int(winning_entry["uid"])),
            "winner_uid": int(winning_entry["uid"]),
            "winning_nonce": int(winning_entry["nonce"])}


def verify_proof(proof: dict[str, Any]) -> bool:
    """Verify a settled public proof without database access."""
    try:
        if proof.get("algorithm") != ALGORITHM:
            return False
        secret_hex = proof["secret"]
        secret = bytes.fromhex(secret_hex)
        if len(secret) != 32 or hashlib.sha256(secret).hexdigest() != proof["commitment"]:
            return False
        public_entries = proof["entries"]
        if not isinstance(public_entries, list) or not 1 <= len(public_entries) <= MAX_ENTRIES:
            return False
        entries = []
        for e in public_entries:
            player_ref = e["player_ref"]
            if not isinstance(player_ref, str) or not re.fullmatch(r"[0-9a-f]{24}", player_ref):
                return False
            amount = _positive_int(e["amount_cents"], "amount_cents")
            nonce = e["nonce"]
            if isinstance(nonce, bool) or not isinstance(nonce, int) or nonce < 0:
                return False
            entries.append({"player_ref": player_ref, "amount_cents": amount,
                            "client_seed": _clean_seed(e["client_seed"]), "nonce": nonce})
        if proof.get("status") == "REFUNDED":
            refs = {e["player_ref"] for e in entries}
            return (bool(entries) and len(refs) == 1
                    and int(proof["pot_cents"]) == sum(e["amount_cents"] for e in entries)
                    and proof.get("winner_ref") is None
                    and proof.get("refund_ref") == next(iter(refs)))
        if proof.get("status") != "SETTLED":
            return False
        winner_nonce = proof.get("winner_nonce")
        if isinstance(winner_nonce, bool) or not isinstance(winner_nonce, int) or winner_nonce < 0:
            return False
        # Recompute directly from public player refs; the draw implementation's
        # internal helper is kept separate from raw account ids.
        return _verify_draw_for_refs(proof, secret, entries)
    except (KeyError, TypeError, ValueError, OverflowError, PvPError):
        return False


def _verify_draw_for_refs(proof: dict[str, Any], secret: bytes, entries: list[dict[str, Any]]) -> bool:
    compact = [{"player_ref": e["player_ref"], "amount_cents": e["amount_cents"],
                "client_seed": e["client_seed"], "nonce": e["nonce"]} for e in entries]
    transcript = json.dumps(compact, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(transcript).hexdigest()
    if digest != proof.get("transcript_sha256"):
        return False
    pot = sum(e["amount_cents"] for e in entries)
    if pot != int(proof["pot_cents"]) or not 1 <= pot <= MAX_CENTS:
        return False
    domain = b"guess-pvp/draw/v1\0" + proof["round_id"].encode("ascii") + b"\0" + bytes.fromhex(digest)
    counter = int(proof["rejection_counter"])
    if counter < 0 or counter >= 1 << 32:
        return False
    block = hmac.new(secret, domain + counter.to_bytes(8, "big"), hashlib.sha256).digest()
    candidate = int.from_bytes(block, "big")
    ceiling = (1 << 256) - ((1 << 256) % pot)
    if candidate >= ceiling or block.hex() != proof.get("draw_hmac"):
        return False
    ticket = candidate % pot
    if ticket != int(proof["winning_ticket"]):
        return False
    cursor = 0
    winner_ref = None
    winner_nonce = None
    for entry in entries:
        cursor += entry["amount_cents"]
        if ticket < cursor:
            winner_ref = entry["player_ref"]
            winner_nonce = entry["nonce"]
            break
    return (winner_ref == proof.get("winner_ref")
            and winner_nonce == proof.get("winner_nonce"))


def _public_entry_totals(round_doc: dict[str, Any]) -> list[dict[str, Any]]:
    grouped: dict[int, dict[str, Any]] = {}
    for entry in round_doc.get("entries", []):
        uid = int(entry["uid"])
        row = grouped.setdefault(uid, {"name": entry["name"], "stake_cents": 0})
        row["stake_cents"] += int(entry["amount_cents"])
    return list(grouped.values())


def _public_round(round_doc: dict[str, Any] | None, uid: int, now: float | None = None) -> dict[str, Any]:
    if not round_doc:
        return {"round": None}
    current_time = time.time() if now is None else now
    deadline = round_doc.get("cutoff_at")
    spin_started_at = round_doc.get("spin_started_at")
    spin_ends_at = (float(spin_started_at) + SPIN_DURATION_SECONDS
                    if round_doc.get("phase") == "SPINNING" and spin_started_at is not None else None)
    entries = _public_entry_totals(round_doc)
    own_stake = sum(int(e["amount_cents"]) for e in round_doc.get("entries", []) if int(e["uid"]) == uid)
    return {"round": {
        "round_id": round_doc["round_id"],
        "phase": round_doc["phase"],
        "commitment": round_doc["commitment"],
        "created_at": round_doc["created_at"],
        "cutoff_at": deadline,
        "spin_ends_at": spin_ends_at,
        "seconds_remaining": max(0, math.ceil(float(deadline) - current_time)) if deadline is not None else None,
        "participant_count": int(round_doc.get("participant_count", 0)),
        "entries": entries,
        "pot_cents": int(round_doc.get("escrow_cents", 0)),
        "my_stake_cents": own_stake,
        "due": bool(deadline is not None and current_time >= float(deadline)),
        "algorithm": ALGORITHM,
        "rules": {"min_bet_cents": MIN_BET_CENTS, "max_bet_cents": MAX_CENTS,
                  "max_pot_cents": MAX_CENTS, "max_entries": MAX_ENTRIES,
                  "max_participants": MAX_PARTICIPANTS,
                  "single_player_wait_seconds": SINGLE_PLAYER_WAIT_SECONDS,
                  "multiplayer_countdown_seconds": MULTIPLAYER_WAIT_SECONDS,
                  "last_second_extension_window_seconds": EXTENSION_WINDOW_SECONDS,
                  "extended_countdown_seconds": EXTENSION_WINDOW_SECONDS,
                  "winner_payout_cents": "full_pot_no_fee",
                  "single_player_timeout": "full_refund"},
    }}


def _settle_due(old: dict[str, Any], session: Any, users: Any, rounds: Any,
                bets: Any, audit: Any, next_round: dict[str, Any], now: float) -> dict[str, Any] | None:
    deadline = old.get("cutoff_at")
    phase = old.get("phase")
    if phase not in ("OPEN", "WAITING", "COUNTDOWN", "SPINNING") or deadline is None or now < float(deadline):
        return None
    if phase == "SPINNING":
        spin_started_at = old.get("spin_started_at")
        if spin_started_at is None or now < float(spin_started_at) + SPIN_DURATION_SECONDS:
            return None
    entries = list(old.get("entries", []))
    if not entries or len(entries) > MAX_ENTRIES:
        raise PvPError("Round entry count is invalid")
    participant_totals: dict[int, dict[str, Any]] = {}
    for entry in entries:
        uid = int(entry["uid"])
        row = participant_totals.setdefault(uid, {"uid": uid, "name": entry["name"], "stake_cents": 0})
        row["stake_cents"] += int(entry["amount_cents"])
    if phase in ("OPEN", "WAITING", "COUNTDOWN") and len(participant_totals) > 1:
        return None
    pot = sum(row["stake_cents"] for row in participant_totals.values())
    if pot != int(old.get("escrow_cents", -1)) or pot > MAX_CENTS:
        raise PvPError("Round escrow does not balance")

    secret_hex = old["secret_hex"]
    status = "REFUNDED" if len(participant_totals) == 1 else "SETTLED"
    draw = None
    winner_uid = None
    winner_name = None
    winning_nonce = None
    payout_by_uid: dict[int, int] = {}
    if status == "REFUNDED":
        only_uid = next(iter(participant_totals))
        winner_ref = None
        refund_ref = _player_ref(old["round_id"], only_uid)
        payout_by_uid[only_uid] = pot
    else:
        draw = _draw(secret_hex, old["round_id"], entries)
        winner_ref = draw["winner_ref"]
        winner_uid = int(draw["winner_uid"])
        winning_nonce = int(draw["winning_nonce"])
        winning_entry = next(e for e in entries
                             if int(e["uid"]) == winner_uid
                             and int(e["nonce"]) == winning_nonce)
        winner_name = participant_totals[winner_uid]["name"]
        refund_ref = None
        payout_by_uid[winner_uid] = pot

    for recipient, payout in payout_by_uid.items():
        _credit(users, recipient, payout, session)

    proof_entries = [{
        "player_ref": _player_ref(old["round_id"], int(e["uid"])),
        "amount_cents": int(e["amount_cents"]),
        "client_seed": e["client_seed"],
        "nonce": int(e["nonce"]),
    } for e in entries]
    proof = {
        "algorithm": ALGORITHM,
        "round_id": old["round_id"],
        "commitment": old["commitment"],
        "secret": secret_hex,
        "status": status,
        "entries": proof_entries,
        "pot_cents": pot,
        "winner_ref": winner_ref,
    }
    if refund_ref is not None:
        proof["refund_ref"] = refund_ref
    if draw:
        proof.update({k: draw[k] for k in ("transcript_sha256", "draw_hmac", "rejection_counter", "winning_ticket")})
        proof["winner_nonce"] = int(draw["winning_nonce"])
    archive = {
        "_id": old["round_id"],
        "round_id": old["round_id"],
        "status": status,
        "commitment": old["commitment"],
        "created_at": old["created_at"],
        "settled_at": now,
        "pot_cents": pot,
        "winner_id": winner_uid,
        "winner_name": winner_name,
        "participants": [{"uid": uid, "name": v["name"], "stake_cents": v["stake_cents"],
                           "payout_cents": payout_by_uid.get(uid, 0)}
                          for uid, v in participant_totals.items()],
        "proof": proof,
    }
    wheel_players = [
        {"player_ref": _player_ref(old["round_id"], uid),
         "amount_cents": int(player["stake_cents"])}
        for uid, player in participant_totals.items()
    ]
    settlement = {
        "round_id": old["round_id"], "status": status, "pot_cents": pot,
        "winner_name": winner_name, "winner_ref": winner_ref,
        "settled_at": float(now), "players": wheel_players,
    }
    # The archive, wallet credit/refund, receipt finalization, audit entry and
    # next singleton are all committed in the same Mongo transaction.
    rounds.insert_one(archive, session=session)
    for entry in entries:
        if status == "REFUNDED":
            receipt_payout = int(entry["amount_cents"])
        elif int(entry["uid"]) == winner_uid and int(entry["nonce"]) == winning_nonce:
            # The round's full pot is assigned to one receipt, not repeated
            # across a winner's multiple entries.
            receipt_payout = pot
        else:
            receipt_payout = 0
        finalized_receipt = bets.update_one(
            {"_id": entry["receipt_id"], "round_id": old["round_id"], "status": "ACCEPTED"},
            {"$set": {"status": status, "payout_cents": receipt_payout}}, session=session)
        if not finalized_receipt.modified_count:
            raise PvPError("A round bet receipt is missing or already finalized")
    audit.insert_one({"_id": f"settlement:{old['round_id']}", "type": "pvp_settlement",
                      "round_id": old["round_id"], "status": status,
                      "pot_cents": pot, "winner_id": winner_uid,
                      "at": now, "commitment": old["commitment"]}, session=session)
    next_round = dict(next_round)
    next_round["last_settlement"] = settlement
    next_round["version"] = int(old["version"]) + 1
    _replace_current(rounds, old, next_round, session)
    return {**settlement, "commitment": old["commitment"], "proof": proof}


def state(db: Any, uid: Any) -> dict[str, Any]:
    """Read sanitized current round state; performs no database writes."""
    try:
        user_id = _uid(uid)
        _, _, rounds, _, _ = _mongo(db)
        current = rounds.find_one({"_id": CURRENT_ID})
        return {"ok": True, **_public_round(current, user_id)}
    except PvPError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        return {"ok": False, "error": "PvP state is temporarily unavailable"}


def tick(db: Any, uid: Any) -> dict[str, Any]:
    """Advance at most the singleton current round once; call only on an authenticated POST."""
    try:
        _uid(uid)  # Authentication identity is validated even though tick is global.
        now = time.time()
        proposed_next = _new_round(now)
        def operation(session: Any, users: Any, rounds: Any, bets: Any, audit: Any) -> dict[str, Any]:
            transaction_now = time.time()
            current = rounds.find_one({"_id": CURRENT_ID}, session=session)
            if current is None:
                initial_round = dict(proposed_next)
                initial_round["created_at"] = transaction_now
                rounds.insert_one(initial_round, session=session)
                return {"advanced": False, "created": True, "round_id": initial_round["round_id"]}
            if (current.get("phase") in ("OPEN", "WAITING", "COUNTDOWN")
                    and current.get("cutoff_at") is not None
                    and transaction_now >= float(current["cutoff_at"])):
                participants = {int(entry["uid"]) for entry in current.get("entries", [])}
                if len(participants) > 1:
                    spinning = dict(current)
                    spinning.update(phase="SPINNING", spin_started_at=transaction_now,
                                    version=int(current["version"]) + 1)
                    _replace_current(rounds, current, spinning, session)
                    return {"advanced": False, "created": False, "spin_started": True,
                            "round_id": current["round_id"]}
            next_round = dict(proposed_next)
            next_round["created_at"] = transaction_now
            finalized = _settle_due(current, session, users, rounds, bets, audit, next_round, transaction_now)
            if finalized is None:
                prior_settlement = current.get("last_settlement")
                recent_settlement = (
                    prior_settlement if isinstance(prior_settlement, dict)
                    and transaction_now - float(prior_settlement.get("settled_at", 0)) <= 45
                    else None
                )
                result = {"advanced": False, "created": False,
                          "round_id": current["round_id"]}
                if recent_settlement:
                    result["settlement"] = recent_settlement
                return result
            return {"advanced": True, "created": False, "settlement": finalized,
                    "round_id": next_round["round_id"]}
        result = _transact(db, operation)
        return {"ok": True, **result}
    except PvPError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": "MongoDB transaction failed; no non-transactional fallback was attempted",
                "transient": _is_transient(exc)}


def _is_transient(exc: Exception) -> bool:
    try:
        return bool(exc.has_error_label("TransientTransactionError") or exc.has_error_label("UnknownTransactionCommitResult"))
    except Exception:
        return exc.__class__.__name__ in {"AutoReconnect", "NetworkTimeout", "WriteConflict"}


def bet(db: Any, uid: Any, name: Any, amount_cents: Any, request_id: Any,
        round_id: Any, client_seed: Any) -> dict[str, Any]:
    """Accept a stake idempotently; session uid must be supplied by the caller.

    The request id is unique per uid. The durable receipt includes a server HMAC
    ``request_key`` over the normalized payload. Reusing an id with a different
    normalized amount, seed, or round is rejected. Retry the exact same payload
    after network uncertainty.
    """
    try:
        user_id = _uid(uid)
        amount = _positive_int(amount_cents, "amount_cents")
        req_id = _clean_request_id(request_id)
        seed = _clean_seed(client_seed)
        display_name = _clean_name(name)
        if not isinstance(round_id, str) or not 1 <= len(round_id) <= 64 or not re.fullmatch(r"[a-f0-9-]+", round_id):
            raise PvPError("Invalid round_id")
        # First settle an overdue round on this POST. If it rolls forward, this
        # original round_id then fails closed as stale.
        advanced = tick(db, user_id)
        if not advanced.get("ok"):
            return advanced
        receipt_id = _receipt_id(user_id, req_id)
        payload = _payload(user_id, round_id, req_id, amount, seed)
        payload_hash = hashlib.sha256(payload).hexdigest()
        def operation(session: Any, users: Any, rounds: Any, bets: Any, audit: Any) -> dict[str, Any]:
            accepted_at = time.time()
            prior = bets.find_one({"_id": receipt_id}, session=session)
            if prior:
                if prior.get("payload_sha256") != payload_hash:
                    raise PvPError("request_id was already used with a different payload")
                return {"accepted": True, "replayed": True,
                        "request_key": prior["request_key"],
                        "receipt": _public_receipt(prior)}
            current = rounds.find_one({"_id": CURRENT_ID}, session=session)
            if not current or current.get("round_id") != round_id:
                raise PvPError("Round changed; refresh state and retry with a new request_id")
            if current.get("phase") not in ("OPEN", "WAITING", "COUNTDOWN"):
                raise PvPError("Round is not accepting bets")
            cutoff = current.get("cutoff_at")
            if cutoff is not None and accepted_at >= float(cutoff):
                raise PvPError("Betting cutoff passed; refresh state")
            entries = list(current.get("entries", []))
            if len(entries) >= MAX_ENTRIES:
                raise PvPError("Round entry limit reached")
            total = int(current.get("escrow_cents", 0)) + amount
            if total > MAX_CENTS:
                raise PvPError("Round pot would exceed the supported limit")
            participants = {int(e["uid"]) for e in entries}
            if user_id not in participants and len(participants) >= MAX_PARTICIPANTS:
                raise PvPError("Round participant limit reached")
            _debit(users, user_id, amount, session)
            nonce = int(current.get("next_nonce", 0))
            entry = {"uid": user_id, "name": display_name, "amount_cents": amount,
                     "client_seed": seed, "nonce": nonce, "accepted_at": accepted_at,
                     "receipt_id": receipt_id}
            entries.append(entry)
            participants.add(user_id)
            updated = dict(current)
            updated.update(entries=entries, escrow_cents=total,
                           participant_count=len(participants), next_nonce=nonce + 1,
                           version=int(current["version"]) + 1)
            if len(participants) == 1:
                updated["phase"] = "WAITING"
                if current.get("phase") != "WAITING":
                    updated["cutoff_at"] = accepted_at + SINGLE_PLAYER_WAIT_SECONDS
            else:
                if current.get("phase") != "COUNTDOWN":
                    updated["phase"] = "COUNTDOWN"
                    updated["cutoff_at"] = accepted_at + MULTIPLAYER_WAIT_SECONDS
                elif float(cutoff) - accepted_at <= EXTENSION_WINDOW_SECONDS:
                    updated["cutoff_at"] = accepted_at + EXTENSION_WINDOW_SECONDS
            _replace_current(rounds, current, updated, session)
            signature = _request_signature(current["secret_hex"], payload)
            request_key = f"{req_id}.{signature}"
            receipt = {"_id": receipt_id, "uid": user_id, "round_id": round_id,
                       "request_id": req_id, "payload_sha256": payload_hash,
                       "request_key": request_key, "status": "ACCEPTED",
                       "amount_cents": amount, "payout_cents": 0,
                       "client_seed": seed, "nonce": nonce, "name": display_name,
                       "accepted_at": accepted_at}
            bets.insert_one(receipt, session=session)
            audit.insert_one({"_id": f"bet:{receipt_id}", "type": "pvp_bet",
                              "round_id": round_id, "uid": user_id,
                              "amount_cents": amount, "request_id_sha256": hashlib.sha256(req_id.encode()).hexdigest(),
                              "payload_sha256": payload_hash,
                              "request_signature": signature, "nonce": nonce, "at": accepted_at}, session=session)
            return {"accepted": True, "replayed": False, "request_key": request_key,
                    "receipt": _public_receipt(receipt)}
        result = _transact(db, operation)
        return {"ok": True, **result}
    except PvPError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": "MongoDB transaction failed; retry the identical request if the response was lost",
                "transient": _is_transient(exc)}


def _public_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    return {"round_id": receipt["round_id"], "status": receipt["status"],
            "amount_cents": int(receipt["amount_cents"]),
            "payout_cents": int(receipt.get("payout_cents", 0)),
            "nonce": int(receipt["nonce"]), "accepted_at": receipt["accepted_at"]}


def history(db: Any, limit: Any = 20) -> dict[str, Any]:
    """Return recent settled public proofs (secret revealed only post-settlement)."""
    try:
        _, _, rounds, _, _ = _mongo(db)
        n = _positive_int(limit, "limit", MAX_HISTORY)
        rows = list(rounds.find({"_id": {"$ne": CURRENT_ID}}, {"_id": 0}).sort("settled_at", -1).limit(n))
        public = []
        for row in rows:
            public.append({"round_id": row["round_id"], "status": row["status"],
                           "settled_at": row["settled_at"], "pot_cents": int(row["pot_cents"]),
                           "winner_name": row.get("winner_name"),
                           "commitment": row["commitment"], "proof": row["proof"]})
        return {"ok": True, "history": public}
    except PvPError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        return {"ok": False, "error": "PvP history is temporarily unavailable"}


def leaders(db: Any, limit: Any = 10) -> dict[str, Any]:
    """Rank players over at most the latest 1,000 archived rounds (not all-time)."""
    try:
        _, _, rounds, _, _ = _mongo(db)
        n = _positive_int(limit, "limit", 100)
        rows = list(rounds.find({"_id": {"$ne": CURRENT_ID}},
                                {"participants": 1, "settled_at": 1, "status": 1})
                    .sort("settled_at", -1).limit(LEADERBOARD_ROUNDS))
        totals: dict[int, dict[str, Any]] = defaultdict(lambda: {"wins": 0, "stake_cents": 0, "payout_cents": 0, "name": "Player"})
        for row in rows:
            for p in row.get("participants", []):
                uid = int(p["uid"])
                item = totals[uid]
                item["name"] = p.get("name") or item["name"]
                item["stake_cents"] += int(p.get("stake_cents", 0))
                if row.get("status") == "SETTLED":
                    item["payout_cents"] += int(p.get("payout_cents", 0))
                    if int(p.get("payout_cents", 0)) > 0:
                        item["wins"] += 1
        ranked = sorted(totals.items(), key=lambda pair: (-pair[1]["wins"], -pair[1]["payout_cents"], pair[0]))[:n]
        return {"ok": True, "window_rounds": len(rows),
                "leaders": [{"name": value["name"], "wins": value["wins"],
                             "stake_cents": value["stake_cents"], "payout_cents": value["payout_cents"]}
                            for _, value in ranked]}
    except PvPError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        return {"ok": False, "error": "PvP leaderboard is temporarily unavailable"}
