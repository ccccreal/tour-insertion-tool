"""Logins: own login page, session cookie, logout (TOOL_AUTH=session).

Users       a text file, one line per person: "name bcrypt-hash" (the same
            format as Caddy's basic_auth lines, so existing logins can be
            imported). Only hashes are stored. Managed with the command
            `tour-users` (add, passwd, remove, list, import).
Sessions    a random token in a cookie (HttpOnly, Secure, SameSite=Strict),
            valid SESSION_DAYS days. The server keeps only a SHA-256 of the
            token, the user name, the expiry and a fingerprint of the
            user's password hash: logout deletes the session at once, and a
            changed password or a removed user ends all of that user's
            sessions.
Throttle    after MAX_FAILURES wrong logins within LOCK_MINUTES for the same
            user name or the same network, logins from there are refused
            for LOCK_MINUTES (in memory).
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

import bcrypt

COOKIE = "tt_session"
SESSION_DAYS = 7
MAX_FAILURES = 5
LOCK_MINUTES = 15
MIN_PASSWORD = 10
MAX_PASSWORD_BYTES = 72                  # bcrypt uses no more
NEW_HASH_COST = 12
NAME_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")

# checked for unknown names, so that a wrong name takes as long as a wrong password
_DUMMY = bcrypt.hashpw(b"not a password", bcrypt.gensalt(NEW_HASH_COST))


def _write_private(path: Path, text: str) -> None:
    """Atomic write, readable by the owner only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _clean_hash(value: str) -> str | None:
    """A bcrypt hash, also from Caddy's older base64 form; None if not one."""
    value = value.strip()
    if not value.startswith("$2"):
        try:
            value = base64.b64decode(value, validate=True).decode()
        except (ValueError, UnicodeDecodeError):
            return None
    return value if re.fullmatch(r"\$2[aby]\$\d\d\$[./A-Za-z0-9]{53}", value) else None


def _fingerprint(hashed: str) -> str:
    return hashlib.sha256(hashed.encode()).hexdigest()[:16]


class Users:
    """The users file; read again when it changes on disk."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._mtime: float | None = None
        self._users: dict[str, str] = {}
        self._lock = threading.Lock()

    def _load(self) -> dict[str, str]:
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime
            except FileNotFoundError:
                self._users, self._mtime = {}, None
                return self._users
            if mtime != self._mtime:
                users = {}
                for line in self.path.read_text(encoding="utf-8").splitlines():
                    parts = line.split()
                    if len(parts) == 2 and not parts[0].startswith("#"):
                        hashed = _clean_hash(parts[1])
                        if hashed and NAME_RE.match(parts[0]):
                            users[parts[0]] = hashed
                self._users, self._mtime = users, mtime
            return self._users

    def names(self) -> list[str]:
        return sorted(self._load())

    def fingerprint(self, name: str) -> str | None:
        hashed = self._load().get(name)
        return _fingerprint(hashed) if hashed else None

    def check(self, name: str, password: str) -> bool:
        hashed = self._load().get(name)
        given = password.encode("utf-8")
        if len(given) > MAX_PASSWORD_BYTES:
            given = given[:MAX_PASSWORD_BYTES]
        try:
            ok = bcrypt.checkpw(given, (hashed or "").encode() or _DUMMY)
        except ValueError:
            ok = False
        return ok and hashed is not None

    def _save(self, users: dict[str, str]) -> None:
        lines = ["# tour tool logins: name bcrypt-hash (manage with tour-users)"]
        lines += [f"{n} {h}" for n, h in sorted(users.items())]
        _write_private(self.path, "\n".join(lines) + "\n")
        self._mtime = None

    def set(self, name: str, password: str) -> None:
        if not NAME_RE.match(name):
            raise ValueError("name: letters, digits and . _ @ - only")
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"password: at least {MIN_PASSWORD} characters")
        if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
            raise ValueError(f"password: at most {MAX_PASSWORD_BYTES} bytes")
        hashed = bcrypt.hashpw(password.encode("utf-8"),
                               bcrypt.gensalt(NEW_HASH_COST)).decode()
        users = dict(self._load())
        users[name] = hashed
        self._save(users)

    def remove(self, name: str) -> bool:
        users = dict(self._load())
        if users.pop(name, None) is None:
            return False
        self._save(users)
        return True

    def import_lines(self, lines) -> list[str]:
        """Lines "name hash" (e.g. from Caddy's basic_auth block)."""
        users, added = dict(self._load()), []
        for line in lines:
            parts = line.split()
            if len(parts) != 2 or not NAME_RE.match(parts[0]):
                continue
            hashed = _clean_hash(parts[1])
            if hashed:
                users[parts[0]] = hashed
                added.append(parts[0])
        if added:
            self._save(users)
        return added


class Sessions:
    """Sessions in a small JSON file (survive restarts and updates)."""

    def __init__(self, path: str | Path, users: Users, days: float = SESSION_DAYS):
        self.path = Path(path)
        self.users = users
        self.seconds = days * 86400
        self._lock = threading.Lock()
        self._data: dict[str, dict] = {}
        try:
            self._data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._data = {}

    @staticmethod
    def _id(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def _save(self) -> None:
        now = time.time()
        self._data = {k: v for k, v in self._data.items() if v.get("expires", 0) > now}
        try:
            _write_private(self.path, json.dumps(self._data))
        except OSError:
            pass                        # sessions then last until the next restart

    def create(self, user: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._data[self._id(token)] = {"user": user, "expires": time.time() + self.seconds,
                                           "pw": self.users.fingerprint(user)}
            self._save()
        return token

    def user(self, token: str | None) -> str | None:
        if not token or len(token) > 200:
            return None
        with self._lock:
            entry = self._data.get(self._id(token))
        if not entry or entry.get("expires", 0) <= time.time():
            return None
        if self.users.fingerprint(entry["user"]) != entry.get("pw"):
            return None                 # password changed or user removed
        return entry["user"]

    def delete(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            if self._data.pop(self._id(token), None) is not None:
                self._save()


class Throttle:
    """Wrong logins per key (user name, network); in memory."""

    def __init__(self, max_failures: int = MAX_FAILURES, minutes: float = LOCK_MINUTES):
        self.max, self.window = max_failures, minutes * 60
        self._fails: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> deque:
        q = self._fails[key]
        while q and q[0] <= now - self.window:
            q.popleft()
        return q

    def locked(self, keys) -> bool:
        now = time.time()
        with self._lock:
            return any(len(self._recent(k, now)) >= self.max for k in keys)

    def fail(self, keys) -> None:
        now = time.time()
        with self._lock:
            for k in keys:
                self._recent(k, now).append(now)
            if len(self._fails) > 10000:            # forget old keys
                for k in [k for k, q in self._fails.items() if not q]:
                    del self._fails[k]

    def reset(self, keys) -> None:
        with self._lock:
            for k in keys:
                self._fails.pop(k, None)


# --------------------------------------------------------------------------
# tour-users command
# --------------------------------------------------------------------------

def _ask_password() -> str:
    first = getpass.getpass("new password: ")
    if first != getpass.getpass("again: "):
        raise SystemExit("the two passwords differ")
    return first


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="tour-users", description="Manage the logins of the tour tool.")
    p.add_argument("--file", default=os.environ.get("TOOL_USERS_FILE", "users.txt"),
                   help="users file (default: $TOOL_USERS_FILE)")
    sub = p.add_subparsers(dest="command", required=True)
    for name, text in (("add", "add a login (asks for the password)"),
                       ("passwd", "change a password (ends the person's sessions)"),
                       ("remove", "delete a login (ends the person's sessions)")):
        sub.add_parser(name, help=text).add_argument("name")
    sub.add_parser("list", help="show the names")
    sub.add_parser("import", help='read lines "name hash" from stdin, e.g. from the Caddyfile')
    args = p.parse_args(argv)
    users = Users(args.file)
    try:
        if args.command == "list":
            print("\n".join(users.names()) or "(no logins)")
        elif args.command == "import":
            added = users.import_lines(sys.stdin)
            print(f"imported: {', '.join(added) or 'none'}")
        elif args.command == "remove":
            print("removed" if users.remove(args.name) else f"no login {args.name!r}")
        else:
            exists = args.name in users.names()
            if args.command == "add" and exists:
                raise SystemExit(f"{args.name!r} exists already (use passwd)")
            if args.command == "passwd" and not exists:
                raise SystemExit(f"no login {args.name!r}")
            users.set(args.name, _ask_password())
            print("saved")
    except ValueError as error:
        raise SystemExit(str(error)) from error
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
