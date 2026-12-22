"""Signing in on the new pages (server/signin.py): who gets in, what the cookie looks like, how
often somebody may guess, and what happens without a database or while it is down."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from offpeak import auth, db, roles
from server import api, signin
from server.main import app

SECRET = "test-secret"
HASH = auth.hash_password("right", salt="s")
EMAIL = "ann@example.com"


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(db, "database_url", lambda: None)
    monkeypatch.setenv("OFFPEAK_EDITORS", f"Ann Example <{EMAIL}>, ben@example.com")
    monkeypatch.setenv("OFFPEAK_PASSWORD_HASH", HASH)
    monkeypatch.setenv("OFFPEAK_AUTH_SECRET", SECRET)
    api.forget()


@pytest.fixture
def database(engine, monkeypatch):
    """The sign-in with the test database behind it."""
    monkeypatch.setattr(db, "database_url", lambda: "postgresql://used-by-nobody/here")
    monkeypatch.setattr(api, "engine", lambda: engine)
    return engine


def browser() -> TestClient:
    return TestClient(app, base_url="https://testserver")  # https: the cookie is Secure


def sign_in(client, password="right", email=EMAIL, role="home", **more):
    return client.post(
        "/api/sign-in", json={"email": email, "password": password, "role": role}, **more
    )


# ── Accepted ─────────────────────────────────────────────────────────────────


def test_signing_in_opens_the_pages_and_signing_out_closes_them():
    client = browser()
    assert client.get("/api/me").status_code == 401
    r = sign_in(client)
    assert r.status_code == 200 and r.json() == {"role": "home"}
    me = client.get("/api/me")
    assert me.headers["cache-control"] == "private, no-store"
    assert me.json()["name"] == "Ann Example"
    assert me.json()["email"] == EMAIL
    assert me.json()["words"] == roles.words("home")
    assert me.json()["site"]["name"] == "Demo home"
    hours = (me.json()["until_t"] - datetime.now(UTC).timestamp()) / 3600
    assert 23.9 < hours <= 24
    assert client.post("/api/sign-out", json={}).status_code == 200
    assert client.get("/api/me").status_code == 401


def test_the_cookie_cannot_be_read_by_scripts_nor_sent_unencrypted_or_by_other_sites():
    cookie = sign_in(browser()).headers["set-cookie"].lower()
    for part in ("httponly", "secure", "samesite=lax", "path=/", "max-age=86400"):
        assert part in cookie, part
    assert "domain" not in cookie  # only for exactly our own address


def test_the_answers_never_contain_the_token_and_are_never_kept():
    r = sign_in(browser())
    token = r.headers["set-cookie"].split("=", 1)[1].split(";")[0].strip('"')
    assert token not in r.text
    assert r.headers["cache-control"] == "private, no-store"


def test_the_email_may_be_typed_in_capitals_and_with_spaces():
    assert sign_in(browser(), email=" Ann@Example.com ").status_code == 200


# ── Refused ──────────────────────────────────────────────────────────────────


def test_a_wrong_password_and_an_unknown_email_get_the_same_answer():
    wrong = sign_in(browser(), password="wrong")
    unknown = sign_in(browser(), email="nobody@example.com")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {"error": "That email and password do not match."}
    assert "set-cookie" not in wrong.headers and "set-cookie" not in unknown.headers


@pytest.mark.parametrize(
    "body",
    [
        {},
        [],
        {"email": EMAIL, "password": "my-secret-typing"},
        {"email": EMAIL, "password": "my-secret-typing", "role": "admin"},
        {"email": EMAIL, "password": "my-secret-typing" * 100, "role": "home"},
        {"email": ["my-secret-typing"], "password": 5, "role": "home"},
        {"email": "", "password": "my-secret-typing", "role": "home"},
    ],
)
def test_wrong_fields_are_refused_without_repeating_what_was_typed(body):
    r = browser().post("/api/sign-in", json=body)
    assert r.status_code == 422
    assert set(r.json()) == {"error"} and "my-secret-typing" not in r.text


def test_a_form_or_plain_text_from_elsewhere_is_not_accepted_as_json():
    """Other sites can only send these two kinds without the browser asking us first."""
    text_body = f'{{"email": "{EMAIL}", "password": "right", "role": "home"}}'
    for kind in ("text/plain", "application/x-www-form-urlencoded"):
        r = browser().post("/api/sign-in", content=text_body, headers={"content-type": kind})
        assert r.status_code == 422, kind
        r = browser().post("/api/sign-out", content="{}", headers={"content-type": kind})
        assert r.status_code == 422 and "set-cookie" not in r.headers, kind
    assert browser().post("/api/sign-in", content=text_body).status_code == 422
    assert browser().post("/api/sign-out").status_code == 422


def test_only_signing_in_and_out_is_open_to_everyone():
    """Like the list in test_server_api.py: a new address here is closed until someone decides
    in this test that it is open."""
    open_to_all = {"/api/sign-in", "/api/sign-out"}
    for route in signin.router.routes:
        if route.path not in open_to_all:
            for method in route.methods:
                r = browser().request(method, route.path)
                assert r.status_code == 401, route.path


@pytest.mark.parametrize("path", ["/api/sign-in", "/api/sign-out"])
@pytest.mark.parametrize("origin", ["cross-site", "same-site"])
def test_other_websites_cannot_sign_a_visitor_in_or_out(path, origin):
    body = {"email": EMAIL, "password": "right", "role": "home"}
    r = browser().post(path, json=body, headers={"sec-fetch-site": origin})
    assert r.status_code == 403 and "set-cookie" not in r.headers


def test_our_own_page_may():
    assert sign_in(browser(), headers={"sec-fetch-site": "same-origin"}).status_code == 200


@pytest.mark.parametrize(
    "name", ["OFFPEAK_EDITORS", "OFFPEAK_PASSWORD_HASH", "OFFPEAK_AUTH_SECRET"]
)
def test_without_its_settings_nobody_can_sign_in(monkeypatch, name):
    monkeypatch.delenv(name)
    r = sign_in(browser())
    assert r.status_code == 503 and "not set up" in r.json()["error"]


# ── Guessing ─────────────────────────────────────────────────────────────────


def guess_until_paused(email=EMAIL):
    for _ in range(auth.MAX_ATTEMPTS):
        assert sign_in(browser(), password="wrong", email=email).status_code == 401


def check_the_pause():
    guess_until_paused()
    r = sign_in(browser())  # even the right password has to wait now
    assert r.status_code == 429 and r.headers["retry-after"] == "300"
    assert "set-cookie" not in r.headers
    assert sign_in(browser(), email=EMAIL.upper()).status_code == 429  # the same account
    assert sign_in(browser(), email="ben@example.com").status_code == 200  # another one


def test_five_wrong_passwords_pause_an_email():
    check_the_pause()


def test_right_passwords_do_not_count():
    for _ in range(auth.MAX_ATTEMPTS + 2):
        assert sign_in(browser()).status_code == 200


def test_the_pause_in_memory_ends_after_five_minutes():
    now = datetime.now(UTC)
    for _ in range(auth.MAX_ATTEMPTS):
        assert auth.take_try(EMAIL, now)
    assert not auth.take_try(EMAIL, now + timedelta(minutes=4))
    assert auth.take_try(EMAIL, now + timedelta(minutes=5))


def test_the_pause_holds_for_every_copy_of_the_api(database):
    check_the_pause()
    auth.forget_failures()  # a new copy, whose own memory is empty
    assert sign_in(browser()).status_code == 429


def test_the_pause_in_the_database_ends_after_five_minutes(database):
    guess_until_paused()
    with database.begin() as conn:
        conn.execute(text("update login_attempts set at = at - interval '5 minutes'"))
    assert sign_in(browser()).status_code == 200
    with database.connect() as conn:  # and the old rows are gone
        assert conn.execute(text("select count(*) from login_attempts")).scalar() == 0


def test_guesses_sent_at_the_same_moment_are_all_counted(database):
    with ThreadPoolExecutor(12) as pool:
        codes = list(pool.map(lambda _: sign_in(browser(), "wrong").status_code, range(12)))
    assert sorted(codes) == [401] * 5 + [429] * 7


def test_what_was_typed_is_not_stored(database):
    sign_in(browser(), password="wrong", email="oops-my-password")
    with database.connect() as conn:
        key = conn.execute(text("select email_key from login_attempts")).scalar()
    assert "oops" not in key and len(key) == 64


def test_before_the_migration_the_count_is_kept_in_memory(database):
    """A forgotten migration must not lock everybody out, nor allow endless guessing."""
    with database.begin() as conn:
        conn.execute(text("drop table login_attempts"))
    check_the_pause()


def test_a_database_that_goes_away_gives_no_new_tries(database, monkeypatch):
    def gone(*args):
        raise OperationalError("select", {}, Exception("connection to 10.0.0.1 lost"))

    monkeypatch.setattr(db, "take_login_try", gone)
    right, wrong = sign_in(browser()), sign_in(browser(), password="wrong")
    assert right.status_code == wrong.status_code == 503  # and nothing tells them apart
    assert right.json() == wrong.json() and "10.0.0.1" not in right.text


# ── The role ─────────────────────────────────────────────────────────────────


def test_the_first_sign_in_stores_the_role_and_the_other_card_is_then_refused(database):
    assert sign_in(browser(), role="business").json() == {"role": "business"}
    assert db.read_role(database, EMAIL) == "business"
    r = sign_in(browser(), role="home")
    assert r.status_code == 409 and "Business" in r.json()["error"]
    assert "set-cookie" not in r.headers
    assert sign_in(browser(), role="business").status_code == 200


def test_two_first_sign_ins_at_once_cannot_give_two_roles(database, monkeypatch):
    """The other one was faster: the database keeps its role and this one is refused."""
    db.claim_role(database, EMAIL, "business")
    monkeypatch.setattr(db, "read_role", lambda *a, real=db.read_role, seen=[]: (
        real(*a) if seen else seen.append(1)
    ))  # fmt: skip
    assert sign_in(browser(), role="home").status_code == 409


def test_a_wrong_password_never_stores_a_role(database):
    sign_in(browser(), password="wrong")
    assert db.read_role(database, EMAIL) is None


def test_while_the_database_is_down_nobody_gets_a_role_unchecked(monkeypatch):
    monkeypatch.setattr(db, "database_url", lambda: "postgresql://u:p@127.0.0.1:1/x")
    r = sign_in(browser())
    assert r.status_code == 503 and "set-cookie" not in r.headers
    assert "127.0.0.1" not in r.text


def test_a_missing_accounts_table_refuses_the_sign_in(database):
    with database.begin() as conn:
        conn.execute(text("drop table accounts"))
    r = sign_in(browser())
    assert r.status_code == 503 and "set-cookie" not in r.headers
