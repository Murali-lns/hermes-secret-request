"""Secret Request store: pending requests and saved secrets in one private JSON file.

Pure Python with no Hermes imports at module level, so the agent half (__init__.py) and the
dashboard router (dashboard/plugin_api.py) can each load their own copy. They share the file,
so every read-modify-write holds an fcntl lock.

File layout (mode 0600, inside a 0700 directory):
    {"requests": {id: {..., "session": str}}, "secrets": {NAME: {"value": str, "expires": float, "session": str}}}
The model never sees a value: tools return {{secret:NAME}} references only. Each saved value is bound
to the session that asked for it and resolves only there; asking again for the same NAME from another
session replaces the value and moves the binding.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets as _rand
import tempfile
import time
from pathlib import Path

try:  # Windows has no fcntl; the lock degrades to a no-op there.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

PLUGIN_ID = "secret-request"
NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
REF_RE = re.compile(r"\{\{secret:([A-Z][A-Z0-9_]{1,63})\}\}")
TTL_S = 24 * 3600  # T3 Code keeps a requested value for about 24 hours
REQUEST_TTL_S = 300  # an unanswered request disappears after 5 minutes
MAX_PENDING = 5
MAX_VALUE = 8192
MAX_REASON = 300
MIN_SCRUB_LEN = 6  # shorter values match ordinary text, so they are hidden only where they were used
HEARTBEAT_FRESH_S = 30


def data_dir() -> Path:
    # Always the active profile's own plugin-data folder: an environment override would let every
    # profile share one store.
    from plugins.plugin_storage import plugin_data_dir

    path = Path(plugin_data_dir(PLUGIN_ID))
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
    return path


def _store_path() -> Path:
    return data_dir() / "store.json"


def _heartbeat_path() -> Path:
    return data_dir() / "desktop.heartbeat"


@contextlib.contextmanager
def _locked():
    lock_path = data_dir() / ".lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read() -> dict:
    try:
        with open(_store_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("requests", {})
    data.setdefault("secrets", {})
    return data


def _write(data: dict) -> None:
    folder = data_dir()
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".store-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, _store_path())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _purge(data: dict, now: float) -> None:
    data["secrets"] = {k: v for k, v in data["secrets"].items() if v.get("expires", 0) > now}
    data["requests"] = {
        k: v
        for k, v in data["requests"].items()
        if v.get("status") == "pending" and now - v.get("created", 0) < REQUEST_TTL_S
        or v.get("status") != "pending" and now - v.get("closed", v.get("created", 0)) < REQUEST_TTL_S
    }


def _load(now: float) -> dict:
    data = _read()
    _purge(data, now)
    return data


def check_name(name) -> str:
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ValueError("name must be UPPER_SNAKE_CASE, 2 to 64 characters, starting with a letter (e.g. GITHUB_TOKEN)")
    return name


# ---- desktop presence -------------------------------------------------------------------------

def touch_heartbeat() -> None:
    path = _heartbeat_path()
    path.touch(mode=0o600, exist_ok=True)
    os.utime(path, None)


def desktop_present(now: float | None = None) -> bool:
    now = time.time() if now is None else now
    try:
        return now - _heartbeat_path().stat().st_mtime < HEARTBEAT_FRESH_S
    except FileNotFoundError:
        return False


# ---- requests ---------------------------------------------------------------------------------

def check_session(session_id) -> str:
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("no session id: secrets are bound to the session that asked for them")
    return session_id


def create_request(name, reason, session_id, now: float | None = None) -> str:
    now = time.time() if now is None else now
    name = check_name(name)
    session_id = check_session(session_id)
    reason = (reason or "").strip()[:MAX_REASON] if isinstance(reason, str) else ""
    with _locked():
        data = _load(now)
        pending = [r for r in data["requests"].values() if r["status"] == "pending"]
        if len(pending) >= MAX_PENDING:
            raise ValueError(f"too many open secret requests ({MAX_PENDING}); wait for the user to answer them")
        rid = _rand.token_hex(8)
        data["requests"][rid] = {"id": rid, "name": name, "reason": reason, "created": now, "status": "pending",
                                 "session": session_id}
        _write(data)
    return rid


def pending(now: float | None = None) -> list[dict]:
    """Open requests for the dialog: id, name, reason, created. Never any value."""
    now = time.time() if now is None else now
    with _locked():
        data = _load(now)
    rows = [
        {"id": r["id"], "name": r["name"], "reason": r.get("reason", ""), "created": r["created"]}
        for r in data["requests"].values()
        if r["status"] == "pending"
    ]
    return sorted(rows, key=lambda r: r["created"])


def request_status(rid, now: float | None = None) -> str:
    now = time.time() if now is None else now
    with _locked():
        data = _load(now)
    rec = data["requests"].get(rid)
    return rec["status"] if rec else "expired"


def _close(data: dict, rid: str, status: str, now: float) -> dict:
    rec = data["requests"].get(rid)
    if not rec or rec["status"] != "pending":
        raise ValueError("that request is no longer open")
    rec["status"] = status
    rec["closed"] = now
    return rec


def answer(rid, value, now: float | None = None) -> str:
    now = time.time() if now is None else now
    if not isinstance(rid, str) or not isinstance(value, str):
        raise ValueError("id and value are required")
    if not value or len(value) > MAX_VALUE:
        raise ValueError(f"the value must be 1 to {MAX_VALUE} characters")
    with _locked():
        data = _load(now)
        rec = _close(data, rid, "answered", now)
        data["secrets"][rec["name"]] = {"value": value, "expires": now + TTL_S, "session": rec.get("session", "")}
        _write(data)
    return rec["name"]


def decline(rid, now: float | None = None) -> None:
    now = time.time() if now is None else now
    with _locked():
        data = _load(now)
        _close(data, rid, "declined", now)
        _write(data)


def cancel(rid, now: float | None = None) -> None:
    """Called by the tool when it stops waiting, so the dialog does not linger."""
    now = time.time() if now is None else now
    with _locked():
        data = _load(now)
        rec = data["requests"].get(rid)
        if rec and rec["status"] == "pending":
            rec["status"] = "timeout"
            rec["closed"] = now
            _write(data)


# ---- secrets ----------------------------------------------------------------------------------

def names(session_id=None, now: float | None = None) -> list[dict]:
    """Saved names; the owner's dashboard passes no session and sees all of them."""
    now = time.time() if now is None else now
    with _locked():
        data = _load(now)
    return sorted(
        ({"name": k, "expires_in_minutes": int((v["expires"] - now) // 60)} for k, v in data["secrets"].items()
         if session_id is None or v.get("session") == session_id),
        key=lambda r: r["name"],
    )


def has(name, session_id, now: float | None = None) -> bool:
    return any(r["name"] == name for r in names(check_session(session_id), now))


def forget(name=None, now: float | None = None) -> int:
    now = time.time() if now is None else now
    with _locked():
        data = _load(now)
        if name is None:
            count = len(data["secrets"])
            data["secrets"] = {}
        else:
            count = 1 if data["secrets"].pop(name, None) else 0
        _write(data)
    return count


def _values(now: float, session_id=None) -> dict[str, str]:
    with _locked():
        data = _load(now)
    return {k: v["value"] for k, v in data["secrets"].items() if session_id is None or v.get("session") == session_id}


def resolve(text: str, session_id, now: float | None = None) -> tuple[str, list[str]]:
    """Replace every {{secret:NAME}} saved for this session with its value. Returns (text, missing names)."""
    now = time.time() if now is None else now
    refs = set(REF_RE.findall(text))
    if not refs:
        return text, []
    values = _values(now, check_session(session_id))
    missing = sorted(r for r in refs if r not in values)
    if missing:
        return text, missing
    return REF_RE.sub(lambda m: values[m.group(1)], text), []


def scrub(text: str, short_names=(), now: float | None = None) -> str:
    """Replace saved values found in text with their {{secret:NAME}} reference: every value of
    MIN_SCRUB_LEN or more, plus the shorter ones named in short_names."""
    if not isinstance(text, str) or not text:
        return text
    now = time.time() if now is None else now
    refs = {}
    for name, value in _values(now).items():
        if len(value) >= MIN_SCRUB_LEN or name in short_names:
            refs.setdefault(value, "{{secret:%s}}" % name)
    if not any(value in text for value in refs):
        return text
    # One pass that steps over existing references, so a short value cannot match inside one.
    found = re.compile("|".join([REF_RE.pattern, *map(re.escape, sorted(refs, key=len, reverse=True))]))
    return found.sub(lambda m: refs.get(m.group(0), m.group(0)), text)


def traces(text: str, session_id, now: float | None = None) -> list[str]:
    """The strings to hide wherever Hermes quotes this command after substitution. A value of
    MIN_SCRUB_LEN or more stands alone; a shorter one is taken together with the word before it
    (or after it, at the start), because alone it would match ordinary text."""
    now = time.time() if now is None else now
    values = _values(now, check_session(session_id))
    fill = lambda part: REF_RE.sub(lambda m: values.get(m.group(1), m.group(0)), part)  # noqa: E731
    names = set(REF_RE.findall(text)) & values.keys()
    out = {values[n] for n in names if len(values[n]) >= MIN_SCRUB_LEN}
    short = {n for n in names if len(values[n]) < MIN_SCRUB_LEN}
    words = list(re.finditer(r"\S+", text))
    bare = [not REF_RE.sub("", w.group(0)) for w in words]
    for i, word in enumerate(words):
        if short.isdisjoint(REF_RE.findall(word.group(0))):
            continue
        first = next((j for j in range(i - 1, -1, -1) if not bare[j]), None)
        last = i
        if first is None:
            first = 0
            if bare[i]:
                last = next((j for j in range(i + 1, len(words)) if not bare[j]), i)
        piece = fill(text[words[first].start():words[last].end()])
        if len(piece) >= MIN_SCRUB_LEN:
            out.add(piece)
    return sorted(out)


def mentions_store(text: str) -> bool:
    """True when text names this plugin's data folder or store file."""
    if not isinstance(text, str):
        return False
    folder = str(data_dir())
    home = str(Path.home())
    short = "~" + folder[len(home):] if folder.startswith(home) else folder
    needles = (folder, short, "plugin-data/secret-r", "secret-request/store.json", "desktop.heartbeat")
    return any(n in text for n in needles)
