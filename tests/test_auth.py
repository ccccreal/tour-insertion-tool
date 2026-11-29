"""Own login (TOOL_AUTH=session): users file, sessions, throttle, endpoints."""

from __future__ import annotations

import base64

import bcrypt
import pytest

from tour_insertion import auth
from tour_insertion.auth import COOKIE, Sessions, Throttle, Users

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from tour_insertion.server import create_app  # noqa: E402


@pytest.fixture(autouse=True)
def fast_hashes(monkeypatch):
    monkeypatch.setattr(auth, "NEW_HASH_COST", 4)


def caddy_hash(password: str, cost: int = 4) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(cost)).decode()


def test_users_file(tmp_path):
    users = Users(tmp_path / "users.txt")
    users.set("anna", "correct horse 1")
    assert users.names() == ["anna"]
    assert users.check("anna", "correct horse 1")
    assert not users.check("anna", "wrong password")
    assert not users.check("nobody", "correct horse 1")
    text = (tmp_path / "users.txt").read_text()
    assert "correct horse" not in text and text.count("$2") == 1
    assert oct((tmp_path / "users.txt").stat().st_mode)[-3:] == "600"
    with pytest.raises(ValueError):
        users.set("bert", "short")
    with pytest.raises(ValueError):
        users.set("bad name", "long enough password")
    assert users.remove("anna") and users.names() == []


def test_import_from_caddyfile_lines(tmp_path):
    users = Users(tmp_path / "users.txt")
    plain, old = caddy_hash("password one"), caddy_hash("password two")
    lines = [f"\t\tc.real {plain}\n",
             f"\t\tveloblitz {base64.b64encode(old.encode()).decode()}\n",   # older Caddy
             "basic_auth {\n", "}\n", "junk line with three parts\n"]
    assert users.import_lines(lines) == ["c.real", "veloblitz"]
    assert users.check("c.real", "password one") and users.check("veloblitz", "password two")


def test_sessions(tmp_path):
    users = Users(tmp_path / "users.txt")
    users.set("anna", "correct horse 1")
    sessions = Sessions(tmp_path / "sessions.json", users)
    token = sessions.create("anna")
    assert sessions.user(token) == "anna"
    assert token not in (tmp_path / "sessions.json").read_text()           # only a hash
    assert Sessions(tmp_path / "sessions.json", users).user(token) == "anna"  # restart
    assert sessions.user("forged") is None and sessions.user(None) is None
    users.set("anna", "another password 2")                                # ends sessions
    assert sessions.user(token) is None
    token = sessions.create("anna")
    sessions.delete(token)
    assert sessions.user(token) is None
    old = Sessions(tmp_path / "s2.json", users, days=-1)
    assert old.user(old.create("anna")) is None                            # expired


def test_throttle():
    throttle = Throttle(max_failures=3, minutes=15)
    keys = ["user:anna", "net:1.2.3.0"]
    for _ in range(3):
        assert not throttle.locked(keys)
        throttle.fail(keys)
    assert throttle.locked(keys) and throttle.locked(["net:1.2.3.0"])
    throttle.reset(keys)
    assert not throttle.locked(keys)


@pytest.fixture
def client(tmp_path, monkeypatch):
    users = Users(tmp_path / "users.txt")
    users.set("anna", "correct horse 1")
    monkeypatch.setenv("TOOL_AUTH", "session")
    monkeypatch.setenv("TOOL_USERS_FILE", str(tmp_path / "users.txt"))
    monkeypatch.setenv("TOOL_SESSIONS_FILE", str(tmp_path / "sessions.json"))
    monkeypatch.setenv("TOOL_COOKIE_SECURE", "0")
    return TestClient(create_app(router=None), follow_redirects=False)


def login(client, password="correct horse 1", user="anna"):
    return client.post("/api/login", json={"user": user, "password": password})


def test_login_flow(client):
    assert client.get("/").status_code == 303
    assert client.get("/").headers["location"] == "/login"
    assert client.get("/api/profiles").status_code == 401
    page = client.get("/login")
    assert page.status_code == 200 and "login.js" in page.text
    for path in ("/login.js", "/style.css", "/i18n.js", "/logo.png", "/api/health", "/api/legal"):
        assert client.get(path).status_code == 200, path
    assert client.get("/api/me").json() == {"user": None, "logout": True}

    assert login(client, "wrong").status_code == 401
    r = login(client)
    assert r.status_code == 200 and r.json() == {"user": "anna"}
    cookie = r.headers["set-cookie"]
    assert COOKIE in cookie and "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert "Max-Age=604800" in cookie
    assert client.get("/api/me").json() == {"user": "anna", "logout": True}
    assert client.get("/api/profiles").status_code == 200
    assert client.get("/").status_code == 200

    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/profiles").status_code == 401


def test_secure_cookie_by_default(tmp_path, monkeypatch):
    Users(tmp_path / "u.txt").set("anna", "correct horse 1")
    monkeypatch.setenv("TOOL_AUTH", "session")
    monkeypatch.setenv("TOOL_USERS_FILE", str(tmp_path / "u.txt"))
    monkeypatch.setenv("TOOL_SESSIONS_FILE", str(tmp_path / "s.json"))
    c = TestClient(create_app(router=None), base_url="https://testserver")
    assert "Secure" in login(c).headers["set-cookie"]


def test_too_many_wrong_logins(client):
    for _ in range(5):
        assert login(client, "wrong").status_code == 401
    assert login(client).status_code == 429               # even the right password, for now
    assert login(client, user="other", password="x").status_code == 429   # same network


def test_no_spoofed_user_header_with_sessions(client, monkeypatch):
    r = client.get("/api/profiles", headers={"X-Remote-User": "anna",
                                             "Authorization": "Basic YW5uYTp4"})
    assert r.status_code == 401


def test_changes_only_from_this_site(client):
    login(client)
    r = client.post("/api/schedule", json={"tours": []},
                    headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/schedule", json={"tours": []}, headers={"Origin": "http://testserver"})
    assert r.status_code == 200


def test_tour_users_command(tmp_path, monkeypatch, capsys):
    path = tmp_path / "users.txt"
    answers = iter(["long password 1", "long password 1"])
    monkeypatch.setattr(auth.getpass, "getpass", lambda prompt="": next(answers))
    assert auth.main(["--file", str(path), "add", "anna"]) == 0
    assert auth.main(["--file", str(path), "list"]) == 0
    assert "anna" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        auth.main(["--file", str(path), "add", "anna"])         # exists
    assert auth.main(["--file", str(path), "remove", "anna"]) == 0
    assert Users(path).names() == []
