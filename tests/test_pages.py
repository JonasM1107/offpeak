"""The pages in public/: made from the current views, complete, with nothing from other servers,
and with the browser told to run no script but ours."""

import base64
import hashlib
import json
import re
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from offpeak import roles
from scripts import build_pages
from server.main import app

ROOT = Path(__file__).parent.parent
PUBLIC = ROOT / "public"
MADE = build_pages.build()
HTML = sorted(p.relative_to(PUBLIC).as_posix() for p in PUBLIC.rglob("*.html"))
OWN_CODE = [
    p for p in PUBLIC.rglob("*") if p.suffix in {".html", ".js", ".css"} and "vendor" not in p.parts
]
client = TestClient(app, base_url="https://testserver")


def test_the_made_pages_are_up_to_date():
    """After a change in app/ui/web/ or app/static/: uv run python scripts/build_pages.py"""
    assert build_pages.existing() == set(MADE)
    old = [name for name, content in MADE.items() if (PUBLIC / name).read_bytes() != content]
    assert old == [], "run: uv run python scripts/build_pages.py"


def test_a_changed_source_stops_the_script_instead_of_making_half_a_page():
    with pytest.raises(ValueError):
        build_pages.swap("<p>new</p>", "<p>old</p>", "")
    with pytest.raises(ValueError):
        build_pages.swap_block("a b a", "a", "b", "")


@pytest.mark.parametrize(
    "path", ["/", "/login/", "/dashboard/", "/power/", "/weather/", "/outlook/"]
)
def test_every_page_opens(path):
    page = client.get(path)
    assert page.status_code == 200 and "offpeak" in page.text


def test_an_unknown_address_gets_a_page_that_says_so(monkeypatch):
    here = client.get("/savings")
    # on Vercel public/ is not next to the API but on the CDN
    monkeypatch.setattr(
        app.router, "routes", [r for r in app.router.routes if getattr(r, "name", "") != "public"]
    )
    on_vercel = client.get("/savings")
    for page in (here, on_vercel):
        assert page.status_code == 404 and "does not exist" in page.text
        assert page.headers["content-type"].startswith("text/html")
    api = client.get("/api/nothing-here")
    assert api.status_code == 404 and set(api.json()) == {"error"}


@pytest.mark.parametrize("name", HTML)
def test_every_file_a_page_names_exists(name):
    page = (PUBLIC / name).read_text()
    for link in re.findall(r'(?:src|href)="(/[^"#?]*)', page):
        file = PUBLIC / link.lstrip("/")
        assert (file / "index.html" if link.endswith("/") else file).is_file(), link


@pytest.mark.parametrize("file", OWN_CODE, ids=lambda p: p.relative_to(PUBLIC).as_posix())
def test_nothing_is_loaded_from_another_server(file):
    """Neither scripts nor fonts: no outage elsewhere breaks a page, and no visitor's address
    is passed on. (Links to the Streamlit app are links, nothing is loaded from there.)"""
    text = file.read_text()
    assert not re.search(r'src="(https?:)?//', text)
    assert not re.search(r'<link[^>]+href="(https?:)?//', text)
    assert not re.search(r"(url\(|@import|import\(|fetch\()\s*['\"]?(https?:)?//", text)


@pytest.mark.parametrize("name", HTML)
def test_only_our_own_scripts_may_run(name):
    page = (PUBLIC / name).read_text()
    policy = re.search(r'Content-Security-Policy" content="([^"]+)"', page).group(1)
    rules = {r.split()[0]: r.split()[1:] for r in policy.split(";")}
    scripts = rules.get("script-src", rules["default-src"])
    assert "'unsafe-inline'" not in scripts and "'unsafe-eval'" not in scripts
    assert not any(s.startswith("http") or s == "*" for s in scripts)
    assert rules["object-src"] == rules["base-uri"] == ["'none'"]
    # every script written in the page is named by its fingerprint, or it would not run
    for code in re.findall(r"<script(?![^>]*\ssrc=)[^>]*>(.*?)</script>", page, flags=re.S):
        fingerprint = base64.b64encode(hashlib.sha256(code.encode()).digest()).decode()
        assert f"'sha256-{fingerprint}'" in scripts
    # scripts in attributes (onclick="...") never run under this policy: there must be none
    markup = re.sub(r"<(script|style).*?</\1>", "", page, flags=re.S)
    assert not re.search(r"<[^>]+\son\w+=", markup)


def test_the_pages_hold_no_data_and_no_streamlit_leftovers():
    for name in ("dashboard", "prices", "weather", "outlook"):
        page = MADE[f"views/{name}.html"].decode()
        assert "__DATA__" not in page and "<!--KIT-->" not in page
    landing = MADE["index.html"].decode()
    assert "<!--FIELD-->" not in landing and "app/static/" not in landing
    assert "?login" not in landing and landing.count('data-login href="/login/"') >= 3


def test_the_sign_in_shows_the_same_roles_as_the_streamlit_app():
    page = unescape((PUBLIC / "login" / "index.html").read_text())
    assert re.findall(r'data-role="(\w+)"', page) == list(roles.ROLES)
    for role in roles.ROLES:
        assert f"<h3>{roles.LABELS[role]}</h3>" in page
        assert f"<p>{roles.PITCH[role]}</p>" in page


def test_after_the_sign_in_only_our_own_pages_can_follow():
    """?next= comes from the address, which anybody can write: the script knows a fixed list."""
    script = (PUBLIC / "assets" / "login.js").read_text()
    pages = re.search(r"const PAGES = \[([^\]]+)\]", script).group(1)
    for path in re.findall(r"'([^']+)'", pages):
        assert re.fullmatch(r"/\w+/", path) and (PUBLIC / path.strip("/")).is_dir()


def test_vercel_sends_the_protecting_headers_with_every_page():
    rules = json.loads((ROOT / "vercel.json").read_text())["headers"]
    everywhere = next(r for r in rules if r["source"] == "/(.*)")
    sent = {h["key"]: h["value"] for h in everywhere["headers"]}
    assert sent["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'self'" in sent["Content-Security-Policy"]
    # only files whose name changes with their version may be kept for long
    keeps = [r["source"] for r in rules if "immutable" in json.dumps(r)]
    assert keeps == ["/assets/vendor/(.*)"]
