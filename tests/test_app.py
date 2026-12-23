from datetime import UTC, datetime
from pathlib import Path

import pytest
import requests
import streamlit as st
from streamlit.testing.v1 import AppTest

from offpeak import auth, db
from offpeak.markets import energy_charts

APP = Path(__file__).parent.parent / "app" / "main.py"
FIXTURES = Path(__file__).parent / "fixtures"
REAL_FETCH = energy_charts.fetch_day_ahead  # kept, because saved_sources replaces it


@pytest.fixture(autouse=True)
def offline(monkeypatch, saved_sources):
    """The pages normally call the APIs; in tests they get the saved responses instead
    (saved_sources in conftest.py), and never touch a database, even if a .env with
    DATABASE_URL exists."""
    monkeypatch.setattr(db, "database_url", lambda: None)
    # the app is behind a login: tests sign in as a test editor (see signed_in_app)
    monkeypatch.setenv("OFFPEAK_EDITORS", "test@example.com")
    monkeypatch.setenv("OFFPEAK_PASSWORD_HASH", auth.hash_password("pw", salt="s"))
    monkeypatch.setenv("OFFPEAK_AUTH_SECRET", "test-secret")


def signed_in_app() -> AppTest:
    """The app as a signed-in team member sees it."""
    at = AppTest.from_file(str(APP), default_timeout=30)
    at.session_state["editor_token"] = auth.make_token(
        "test@example.com", datetime.now(UTC), "test-secret"
    )
    return at


def test_app_starts_without_errors():
    at = signed_in_app().run()
    assert not at.exception


@pytest.mark.parametrize(
    "page",
    [
        "views/site.py",
        "views/analytics.py",
        "views/weather.py",
        "views/outlook.py",
        "views/cockpit.py",
        "views/savings.py",
        "views/components.py",
        "views/settings.py",
        "views/account.py",
    ],
)
def test_other_pages_load(page):
    at = signed_in_app().run()
    at.switch_page(page).run()
    assert not at.exception


@pytest.mark.parametrize(
    "page",
    ["views/dashboard.py", "views/site.py", "views/analytics.py", "views/outlook.py"]
    + ["views/cockpit.py", "views/savings.py", "views/components.py"],
)
def test_pages_load_while_energy_charts_does_not_answer(page, monkeypatch):
    """No database and no answer from Energy-Charts: every page that uses prices still opens."""

    def no_answer(*args, **kwargs):
        raise requests.Timeout("no answer in time")

    monkeypatch.setattr(energy_charts, "fetch_day_ahead", REAL_FETCH)
    monkeypatch.setattr(energy_charts.http, "get", no_answer)
    st.cache_data.clear()  # prices kept from an earlier test would hide the outage
    at = signed_in_app()
    at.switch_page(page).run()
    assert not at.exception
    if page in ("views/analytics.py", "views/outlook.py"):  # nothing to show without prices
        assert any("could not be loaded right now" in i.value for i in at.info)


@pytest.mark.parametrize(
    "page",
    ["views/dashboard.py", "views/site.py", "views/analytics.py", "views/weather.py"]
    + ["views/outlook.py", "views/savings.py"],
)
def test_pages_do_not_use_the_removed_html_frame(page, monkeypatch):
    """Streamlit removes st.components.v1.html (deprecated, removal after 2026-06-01): a newer
    Streamlit would break every page still using it. Pretend it is gone already; the pages with
    an HTML view must still load (they use st.iframe)."""
    import streamlit.components.v1 as components

    def removed(*args, **kwargs):
        raise AttributeError("st.components.v1.html was removed from Streamlit")

    monkeypatch.setattr(components, "html", removed)
    at = signed_in_app().run()
    at.switch_page(page).run()
    assert not at.exception


def test_site_scene_payload_is_embedded_safely():
    import sys

    sys.path.insert(0, str(APP.parent))
    from datetime import date

    from ui import site_scene

    from offpeak import demo_site
    from offpeak.tariffs import germany_2026

    tariff = germany_2026()
    inputs = demo_site.hourly_inputs(None, None, "Europe/Berlin")
    inputs = demo_site.apply_tariff(inputs, tariff, date(2026, 11, 11))
    site = {"name": "</script><b>x</b>", "city": "Köln", "zone": "DE-LU", "date": "2026-11-11"}
    html = site_scene.render_html(site_scene.payload(inputs, site, 12, tariff))
    assert "__DATA__" not in html
    assert "</script><b>" not in html  # the JSON cannot close the script tag
    assert len(site_scene.payload(inputs, site, 12, tariff)["offpeak"]) == 24


def test_site_scene_carries_the_blender_models():
    import base64
    import gzip
    import sys

    sys.path.insert(0, str(APP.parent))
    from ui import site_scene

    models = site_scene.models()
    for name in ("furnace_hall", "main_hall", "cold_store", "e_truck", "wind_blade", "pv_module"):
        assert name in models
    for packed in models.values():
        assert gzip.decompress(base64.b64decode(packed))[:4] == b"glTF"  # binary glTF
    # all models together stay small enough to send with every Site view
    assert sum(len(v) for v in models.values()) < 600_000


def test_compact_scene_is_only_the_3d_stage():
    """The preview in "Edit site": the page hides everything below the stage."""
    import sys
    from datetime import date

    sys.path.insert(0, str(APP.parent))

    from ui import site_scene

    from offpeak import demo_site
    from offpeak.tariffs import germany_2026

    tariff = germany_2026(pv_kwp=60)
    inputs = demo_site.apply_tariff(
        demo_site.hourly_inputs(None, None, "Europe/Berlin"), tariff, date(2026, 11, 11)
    )
    site = {"name": "Demo", "city": "Köln", "zone": "DE-LU", "date": "2026-11-11"}
    full = site_scene.payload(inputs, site, 12, tariff)
    compact = site_scene.payload(inputs, site, 12, tariff, [], compact=True)
    assert full["compact"] is False and compact["compact"] is True
    assert site_scene.height_for(compact) < site_scene.height_for(full)
    html = site_scene.render_html(compact)
    assert "body.compact section" in html
