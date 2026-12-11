"""#104 The "Songs like" modal opened off-screen.

`main` carries `animation: rise ... both`, whose keyframes animate transform, so main creates a
containing block for position:fixed even in its filled state. A fixed modal swapped in UNDER main is
therefore positioned against main, not the viewport, and lands wherever main happens to be. base.html
already documents this for #conflicts-modal, which lives outside <main> for exactly this reason;
#similar-modal did not, so it inherited the bug.
"""
import re
from pathlib import Path


from yt_playlist.composition.store import Store
from tests.conftest import FakeClient
from tests.web_support import account_client


def _client(store):
    fc = FakeClient(albums={"MPREb_x": {"title": "A", "artists": [{"name": "B"}], "thumbnails": [], "tracks": []}})
    return account_client(store, fc)[0]


def _outside_main(html: str, needle: str) -> bool:
    """Is `needle` outside the <main> element? main's transform would capture a fixed child."""
    assert needle in html, f"{needle} missing entirely"
    end_main = html.rindex("</main>")
    return html.index(needle) > end_main


def test_similar_modal_container_is_outside_main_on_a_playlist_page(store):
    pid = store.playlists.upsert_playlist(store.accounts.upsert_account("x", None, False), "PL1", "Mix", 1, "h", 1.0)
    html = _client(store).get(f"/playlist/{pid}").text
    assert _outside_main(html, 'id="similar-modal"')


def test_similar_modal_container_is_outside_main_on_an_album_page(store):
    html = _client(store).get("/album?browse=MPREb_x").text
    assert _outside_main(html, 'id="similar-modal"')


def test_similar_modal_container_is_declared_once(store):
    """It lives in base.html now, so a page must not also carry its own copy: two elements with the
    same id would make the htmx target ambiguous (it would swap into the first, inside main)."""
    html = _client(store).get("/album?browse=MPREb_x").text
    assert html.count('id="similar-modal"') == 1


def test_similar_results_absorbs_the_row_bleed():
    """#106 .alt-list uses negative horizontal margins so a row hover spans the full width. The scroll
    container must give them room, or they overhang it, and overflow-y:auto forces overflow-x to
    compute to auto: a horizontal scrollbar. Measured: scrollWidth 500 vs clientWidth 494 before."""
    css = (Path(__file__).resolve().parents[1]
           / "src/yt_playlist/web/static/app-styles.css").read_text()
    results = re.search(r"\.modal\.modal-similar #similar-results \{([^}]*)\}", css)
    assert results, "#similar-results rule missing"
    assert "margin-inline: -1.5rem" in results.group(1)
    assert "padding-inline: 1.5rem" in results.group(1)
    bleed = re.search(r"\.modal\.modal-similar \.alt-list \{([^}]*)\}", css)
    assert "-0.4rem" in bleed.group(1), "the padding above must match the bleed it absorbs"


def test_conflicts_modal_still_outside_main(store):
    """The prior art this fix follows: do not regress it."""
    html = _client(store).get("/album?browse=MPREb_x").text
    assert _outside_main(html, 'id="conflicts-modal"')
