"""Short-lived, account-scoped picker hints. No authentication state is stored here."""

import hmac
import json
import logging
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

_TTL = 3600  # Match Hermes' fresh catalog window.
_MAX_BYTES = 64 * 1024
_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,255}")
_NON_CHAT_PREFIXES = ("sam-", "muse-image-", "muse-voice-")


def chat_ids(models: list[str]) -> list[str]:
    """Reject malformed snapshots as a whole; never replace a good one with a partial list."""
    if not isinstance(models, list) or not all(
        isinstance(m, str) and _MODEL_ID.fullmatch(m) for m in models
    ):
        return []
    return list(dict.fromkeys(m for m in models if not m.startswith(_NON_CHAT_PREFIXES)))


def _tag(key: str, snapshot: dict) -> str:
    # Bind the timestamp and ids to the active login without storing an account
    # identifier or a reusable credential fingerprint.
    payload = json.dumps(snapshot, sort_keys=True).encode()
    return hmac.digest(key.encode(), b"muse-code:catalog:v1\0" + payload, "sha256").hex()


def load(path: Path, key: str) -> tuple[str, ...]:
    if not key:
        return ()
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            return ()
        snapshot = json.loads(data)
        if not isinstance(snapshot, dict):
            return ()
        tag = snapshot.pop("tag", None)
        if not isinstance(tag, str) or not hmac.compare_digest(tag, _tag(key, snapshot)):
            return ()
        saved = snapshot.get("saved")
        if not isinstance(saved, int) or not 0 <= time.time() - saved < _TTL:
            return ()
        return tuple(chat_ids(snapshot.get("models", [])))
    except (OSError, ValueError, TypeError, RecursionError):
        return ()


def save(path: Path, key: str, models: list[str]) -> None:
    """Replace one complete snapshot at a time, including on Windows."""
    if not key or not models:
        return
    snapshot = {"saved": int(time.time()), "models": models}
    snapshot["tag"] = _tag(key, snapshot)
    data = json.dumps(snapshot).encode()
    if len(data) > _MAX_BYTES:
        return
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
