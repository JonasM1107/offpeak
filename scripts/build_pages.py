"""Makes the pages for Vercel out of the views the Streamlit app already has.

    uv run python scripts/build_pages.py

Run it after a change in app/ui/web/ or app/static/ and commit the result. While both apps run
(docs/VERCEL.md) there is so one source for each view: app/ui/web/. This script writes

- public/index.html      the landing page
- public/views/          dashboard, prices, weather, outlook and the sign-in's background, with
                         the files they share (kit.css, kit.js, field.js)
- public/static/         copies of app/static/ (pictures, 3D models, three.js)

Never edit those; tests/test_pages.py fails if they are not what this script makes. The other
files in public/ (the frame around the views, the sign-in) are written by hand.

Every page made here says which scripts may run in it: files from our own site, and the scripts
written in the page itself, each named by its fingerprint (Content-Security-Policy). If somebody
managed to get a script into a page, for example through the name of a machine, the browser
would refuse to run it.
"""

import base64
import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
WEB = ROOT / "app" / "ui" / "web"
STATIC = ROOT / "app" / "static"
PUBLIC = ROOT / "public"

VIEWS = ("dashboard", "prices", "weather", "outlook")
SHARED = ("kit.css", "kit.js", "field.js")

KIT = """<link rel="stylesheet" href="/assets/fonts.css">
<link rel="stylesheet" href="/views/kit.css">
<script src="/assets/vendor/echarts-5.5.0/echarts.min.js"></script>
<script src="/views/kit.js"></script>"""

# In Streamlit, Python writes the data into the view. Here the page around the view has fetched
# it (public/assets/app.js). If the view then fails, that page shows a message instead.
DATA = """<script>
let drawn = false;  // a small mistake later on must not take a drawn page away
addEventListener('load', () => { drawn = true; });
// e.error is only there for a real mistake in a script, not for the browser's harmless remarks
// (about a ResizeObserver, for example)
addEventListener('error', e => {
  if (e.error && !drawn && parent.viewFailed) parent.viewFailed();
});
window.OFFPEAK = parent.offpeakData;
if (parent === window) location.replace('/');  // opened on its own: there is no data here
</script>"""

COCKPIT = 'href="https://offpeak.streamlit.app/cockpit" target="_blank" rel="noopener"'

NOTE = "<!-- Made by scripts/build_pages.py from {source}. Do not edit. -->"

# Where the landing page's 3D parts find three.js. In Streamlit the page works this out in the
# browser, because it does not know its own address there.
IMPORT_MAP = """<script type="importmap">
{ "imports": { "three": "/static/vendor/three/build/three.module.min.js",
  "three/addons/": "/static/vendor/three/examples/jsm/" } }
</script>"""


def swap(page: str, old: str, new: str) -> str:
    """Replace `old`, and stop if it is not there: the source has then changed, and a page
    that is only half converted must not be written."""
    if old not in page:
        raise ValueError(f"not found in the page: {old[:60]!r}")
    return page.replace(old, new)


def swap_block(page: str, start: str, end: str, new: str) -> str:
    """Replace everything from `start` to the next `end`; both must be there."""
    if page.count(start) != 1:
        raise ValueError(f"expected once in the page: {start[:60]!r}")
    first = page.index(start)
    return page[:first] + new + page[page.index(end, first) + len(end) :]


def allow_only_own_scripts(page: str) -> str:
    """Put the Content-Security-Policy into the page (see the top of this file)."""
    prints = [
        f"'sha256-{base64.b64encode(hashlib.sha256(code.encode()).digest()).decode()}'"
        for code in re.findall(r"<script(?![^>]*\ssrc=)[^>]*>(.*?)</script>", page, flags=re.S)
    ]
    policy = (
        f"default-src 'self'; script-src 'self' {' '.join(prints)}; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
        "connect-src 'self' data: blob:; object-src 'none'; base-uri 'none'; form-action 'self'"
    )
    meta = f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
    return swap(page, '<meta charset="utf-8">', f'<meta charset="utf-8">\n{meta}')


def finish(page: str, source: str) -> bytes:
    page = swap(page, "<head>", "<head>\n" + NOTE.format(source=source))
    return allow_only_own_scripts(page).encode()


def view(name: str) -> bytes:
    page = (WEB / f"{name}.html").read_text(encoding="utf-8")
    page = swap(page, "<!--KIT-->", KIT)
    page = swap(page, "<script>window.OFFPEAK = __DATA__;</script>", DATA)
    if name == "dashboard":  # the cockpit has not moved yet: it opens in the Streamlit app
        page = swap(page, 'href="/cockpit" target="_top"', COCKPIT)
    return finish(page, f"app/ui/web/{name}.html")


def login_background() -> bytes:
    page = (WEB / "login_bg.html").read_text(encoding="utf-8")
    page = swap(page, "<!--FIELD-->", '<script src="/views/field.js"></script>')
    return finish(page, "app/ui/web/login_bg.html")


def landing() -> bytes:
    page = (WEB / "landing.html").read_text(encoding="utf-8")
    page = swap(page, "<!--FIELD-->", '<script src="/views/field.js"></script>')
    page = swap(page, '<link rel="preconnect" href="https://fonts.googleapis.com">\n', "")
    page = swap_block(
        page,
        '<link href="https://fonts.googleapis.com/',
        ">",
        '<link rel="stylesheet" href="/assets/fonts.css">',
    )
    page = swap_block(
        page, "<script>\n  // The import map, with full addresses", "</script>", IMPORT_MAP
    )
    page = swap(page, 'href="https://offpeak.streamlit.app/?login" target="_top"', 'href="/login/"')
    page = swap(page, "app/static/", "/static/")
    return finish(page, "app/ui/web/landing.html")


def build() -> dict[str, bytes]:
    """Every file this script makes: its path inside public/ and its content."""
    made = {"index.html": landing(), "views/login_bg.html": login_background()}
    made |= {f"views/{name}.html": view(name) for name in VIEWS}
    made |= {f"views/{name}": (WEB / name).read_bytes() for name in SHARED}
    for file in sorted(STATIC.rglob("*")):
        if file.is_file() and file.name != "README.md":
            made[f"static/{file.relative_to(STATIC).as_posix()}"] = file.read_bytes()
    return made


def existing() -> set[str]:
    """The files that are now in the places this script writes to."""
    found = {"index.html"} if (PUBLIC / "index.html").is_file() else set()
    for folder in ("views", "static"):
        found |= {
            f.relative_to(PUBLIC).as_posix() for f in (PUBLIC / folder).rglob("*") if f.is_file()
        }
    return found


def main() -> None:
    made = build()
    for name in existing() - set(made):  # its source is gone
        (PUBLIC / name).unlink()
    for name, content in made.items():
        file = PUBLIC / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
    print(f"{len(made)} files written to public/")


if __name__ == "__main__":
    main()
