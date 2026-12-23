"""The shell and the ES-module bundle: how the app wires the vendored ``src/js_bundle.py``.

The component itself (import scanner, esbuild call, chunk graph) is proven where it is
published; this holds the app's side: the preload marker, the shell on the bundle once it
is built, the bundle route (ahead of the static mount), and the stamp every link carries.
No test here runs Node: a finished bundle is handed to the host as data.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from app.webapp.routers import misc
from app.webapp.routers._helpers import STATIC_DIR
from app.webapp.routers.misc import JS_BUNDLE_ENV, SHELL_ENTRY, build_js_bundle_host
from app.webapp.server import create_app
from src.js_bundle import BUNDLE_DIR, JsBundle, static_import_closure
from src.web.static_versioning import compute_asset_hashes, fleet_hash_of, rewrite_index_html
from src.web.webapp_config import WebappConfig

JS = "text/javascript; charset=utf-8"
CHUNK = "chunk-ABCD1234.js"
LOOPBACK = ("127.0.0.1", 5555)


def _bundle() -> JsBundle:
    """A finished bundle: the entry imports one shared chunk."""
    return JsBundle(
        files={
            "main.js": (b"/* entry */", JS),
            CHUNK: (b"/* shared */", JS),
            "main.js.map": (b"{}", "application/json"),
        },
        entries={SHELL_ENTRY: "main.js"},
        imports={"main.js": [CHUNK]},
    )


def _app() -> FastAPI:
    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token="")
    return app


def _client(app: FastAPI) -> TestClient:
    return TestClient(app, client=LOOPBACK)


def _preloads(html: str) -> list[str]:
    return re.findall(r'<link rel="modulepreload" href="([^"]+)">', html)


def _fleet_hash() -> str:
    return fleet_hash_of(compute_asset_hashes(STATIC_DIR))


def test_the_suite_serves_separate_modules_and_the_marker_names_the_whole_graph() -> None:
    app = _app()
    assert app.state.js_bundle is None  # tests/conftest.py switches the build off
    html = _client(app).get("/").text
    stamp = f"?v={_fleet_hash()}"
    assert f'<script type="module" src="/static/{SHELL_ENTRY}{stamp}"></script>' in html
    # One link per module the entry reaches, so the browser asks for the graph at once.
    graph = static_import_closure(STATIC_DIR, SHELL_ENTRY)
    assert len(graph) > 20  # a deep graph: the reason the bundle exists
    assert _preloads(html) == [f"/static/{m}{stamp}" for m in graph]
    assert "@modulepreload" not in html


def test_the_shell_loads_the_bundle_once_it_is_built(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(JS_BUNDLE_ENV)
    app = _app()
    host = app.state.js_bundle
    assert host is not None
    stamp = f"?v={_fleet_hash()}"
    client = _client(app)
    # The source graph names the entry first until the build lands.
    assert _preloads(client.get("/").text)[0] == f"/static/{SHELL_ENTRY}{stamp}"
    host.bundle = _bundle()
    html = client.get("/").text
    assert _preloads(html) == [
        f"/static/{BUNDLE_DIR}/main.js{stamp}",
        f"/static/{BUNDLE_DIR}/{CHUNK}{stamp}",
    ]
    assert f'<script type="module" src="/static/{BUNDLE_DIR}/main.js{stamp}"></script>' in html
    assert f'src="/static/{SHELL_ENTRY}' not in html


def test_the_bundle_landing_is_a_new_page_for_a_revalidating_phone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(JS_BUNDLE_ENV)
    app = _app()
    client = _client(app)
    before = client.get("/").headers["etag"]
    app.state.js_bundle.bundle = _bundle()
    assert client.get("/", headers={"If-None-Match": before}).status_code == 200


def test_the_bundle_route_serves_a_built_file_and_answers_404_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(JS_BUNDLE_ENV)
    app = _app()
    client = _client(app)
    assert client.get(f"/static/{BUNDLE_DIR}/main.js").status_code == 404  # not built yet
    app.state.js_bundle.bundle = _bundle()
    hit = client.get(f"/static/{BUNDLE_DIR}/{CHUNK}")
    assert hit.status_code == 200 and hit.content == b"/* shared */"
    assert hit.headers["cache-control"] == "public, max-age=31536000, immutable"
    source_map = client.get(f"/static/{BUNDLE_DIR}/main.js.map")
    assert source_map.headers["content-type"].startswith("application/json")
    assert client.get(f"/static/{BUNDLE_DIR}/missing.js").status_code == 404
    # The ordinary static mount still answers its own paths.
    assert client.get(f"/static/{SHELL_ENTRY}").status_code == 200


def test_the_bundle_host_is_off_by_switch_and_caches_beside_the_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(JS_BUNDLE_ENV, "off")
    assert build_js_bundle_host(tmp_path, "abc") is None
    monkeypatch.setenv(JS_BUNDLE_ENV, "on")
    seen: list[tuple] = []

    def fake_host(*args: object, **kwargs: object) -> str:
        seen.append((args, kwargs))
        return "host"

    monkeypatch.setattr(misc, "JsBundleHost", fake_host)
    assert build_js_bundle_host(tmp_path, "abc") == "host"
    (static_dir, cache_root, fleet_hash), kwargs = seen[0]
    assert (static_dir, cache_root, fleet_hash) == (STATIC_DIR, tmp_path / BUNDLE_DIR, "abc")
    assert kwargs == {"entry": SHELL_ENTRY}


def test_only_the_bundles_own_links_take_the_stamp() -> None:
    html = (
        '<link rel="modulepreload" href="/static/js-bundle/chunk-X.js?v=old">'
        '<script type="module" src="/static/js-bundle/main.js"></script>'
        '<script src="/static/js-bundle/not-js.txt"></script>'
    )
    out = rewrite_index_html(html, {"main.js": "feedface"})
    assert 'href="/static/js-bundle/chunk-X.js?v=feedface"' in out
    assert 'src="/static/js-bundle/main.js?v=feedface"' in out
    assert 'src="/static/js-bundle/not-js.txt"' in out


def test_no_module_resolves_a_relative_file_against_its_own_url() -> None:
    """The bundle serves every module from ``/static/js-bundle/``, so a path relative to
    ``import.meta.url`` (a worklet, a worker, a data file) would miss its file there."""
    relative_to_self = re.compile(r"""new URL\(\s*['"]\.{1,2}/[^)]*import\.meta\.url""", re.DOTALL)
    hits = [
        path.relative_to(STATIC_DIR).as_posix()
        for path in sorted(STATIC_DIR.rglob("*.js"))
        if "_vendored" not in path.parts
        and relative_to_self.search(path.read_text(encoding="utf-8"))
    ]
    assert hits == []
