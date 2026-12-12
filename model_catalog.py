"""Short-lived, account-scoped picker hints. No authentication state is stored here."""

import hmac
import json
import logging
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

_TTL = 3600  # Match Hermes' fresh catalog window.
_MAX_BYTES = 64 * 1024
_CACHE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/@+-]{0,255}")
_NON_CHAT_PREFIXES = ("sam-", "muse-image-", "muse-voice-")
# Only failed writes need a memory fallback. Keep signed snapshots, never keys.
_pending: dict[Path, tuple[dict, ...]] = {}
_pending_lock = Lock()
_write_lock = Lock()


def chat_ids(models: object) -> list[str]:
    """Keep usable live rows even when the response is unsuitable for storage."""
    if not isinstance(models, list):
        return []
    usable = (
        m for m in models
        if isinstance(m, str) and m and m[0].isalnum() and m.isprintable() and " " not in m
        and not m.startswith(_NON_CHAT_PREFIXES)
    )
    return list(dict.fromkeys(usable))


def cacheable(models: object) -> bool:
    return isinstance(models, list) and all(
        isinstance(m, str) and _CACHE_ID.fullmatch(m) for m in models
    )


def _tag(key: str, snapshot: dict) -> str:
    # Bind the timestamp and ids to the active login without storing an account
    # identifier or a reusable credential fingerprint.
    payload = json.dumps(snapshot, sort_keys=True).encode()
    return hmac.digest(key.encode(), b"muse-code:catalog:v1\0" + payload, "sha256").hex()


def _read(path: Path) -> dict:
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            return {}
        snapshot = json.loads(data)
        return snapshot if isinstance(snapshot, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _valid(snapshot: dict, key: str) -> bool:
    saved = snapshot.get("saved")
    now = time.time()
    if not isinstance(saved, (int, float)) or not now - _TTL < saved <= now:
        return False
    if not cacheable(snapshot.get("models")):
        return False
    fields = snapshot.copy()
    tag = fields.pop("tag", None)
    if not isinstance(tag, str) or not tag.isascii():
        return False
    try:
        return hmac.compare_digest(tag, _tag(key, fields))
    except RecursionError:
        return False


def _latest(path: Path, key: str) -> dict:
    with _pending_lock:
        pending = _pending.get(path, ())
    snapshots = (*pending, _read(path))
    return max((s for s in snapshots if _valid(s, key)), key=lambda s: s["saved"], default={})


def load(path: Path, key: str) -> tuple[str, ...]:
    if not key:
        return ()
    # Hermes prepends the fallback to a live response. If replacement failed,
    # an older file must not add models that the new response just removed.
    latest = _latest(path, key)
    return tuple(chat_ids(latest.get("models", [])))


def _replace(path: Path, snapshot: dict) -> bool:
    data = json.dumps(snapshot).encode()
    if len(data) > _MAX_BYTES:
        return False
    try:
        stream = NamedTemporaryFile(dir=path.parent, delete=False)
        temp = Path(stream.name)
        try:
            with stream:
                stream.write(data)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    except OSError as exc:
        logging.getLogger(__name__).debug("Cannot save model catalog (%s)", type(exc).__name__)
        return False
    return True


def _update_pending(path: Path, key: str, snapshot: dict | None) -> None:
    with _pending_lock:
        # A login switch can reuse the same path. Replace only this login's
        # pending entry and expire old entries without retaining an account id.
        now = time.time()
        remaining = tuple(
            s for s in _pending.get(path, ())
            if now - _TTL < s["saved"] <= now and not _valid(s, key)
        )
        if snapshot is not None:
            remaining += (snapshot,)
        if remaining:
            _pending[path] = remaining
        else:
            _pending.pop(path, None)


def save(path: Path, key: str, models: list[str]) -> None:
    """Keep the latest complete catalog per login, even on a read-only home."""
    if not key or not models or not cacheable(models):
        return
    snapshot = {"saved": time.time(), "models": list(models)}
    snapshot["tag"] = _tag(key, snapshot)
    # Serialize the freshness check and both publication paths. Picker reads
    # never take this lock, so a slow write cannot stall the Desktop picker.
    with _write_lock:
        latest = _latest(path, key)
        if latest and latest["saved"] > snapshot["saved"]:
            return
        persisted = _replace(path, snapshot)
        _update_pending(path, key, None if persisted else snapshot)
