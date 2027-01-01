"""P0 止血修复回归测试：覆盖播放服务 SSRF 防护、JAVDB 切域、JAV321 磁力结构、缓存原子写与 Cookie 兼容。"""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import detail_cache
from lib.jav321_adapter import Jav321Adapter
from javdb_api import JavdbAPI
from gui.controller import Controller


def _load_player_server(allow_stub_flask: bool = False):
    import sys
    import types
    server_path = Path(__file__).resolve().parent.parent / "player" / "av_player_server.py"
    injected = False
    if allow_stub_flask and "flask" not in sys.modules:
        try:
            import flask  # noqa: F401
        except ImportError:
            stub = types.ModuleType("flask")
            class _DummyApp:
                def __init__(self, *a, **kw): pass
                def route(self, *a, **kw):
                    return lambda fn: fn
            stub.Flask = _DummyApp
            stub.request = SimpleNamespace(args={}, headers={}, query_string=b"", method="GET")
            stub.Response = lambda body="", status=200: SimpleNamespace(body=body, status_code=status)
            stub.jsonify = lambda obj: obj
            stub.send_from_directory = lambda *a, **kw: None
            stub.make_response = lambda c: SimpleNamespace(content=c, status_code=200, headers={})
            sys.modules["flask"] = stub
            injected = True
    try:
        spec = importlib.util.spec_from_file_location("av_player_server_test", str(server_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if injected:
            sys.modules.pop("flask", None)


def test_player_ssrf_whitelist_blocks_url_injection():
    mod = _load_player_server(allow_stub_flask=True)
    assert mod._host_allowed("127.0.0.1:8080?.missav.ai") is False
    assert mod._host_allowed("169.254.169.254#.missav.ai") is False
    assert mod._host_allowed("evil.com@missav.ai") is False
    assert mod._host_allowed("localhost") is False
    assert mod._host_allowed("127.0.0.1") is False
    assert mod._host_allowed("surrit.com") is True
    assert mod._host_allowed("cdn.missav.ai") is True
    assert mod._AVID_RE.match("WAAA-705") is not None
    assert mod._AVID_RE.match("bad..avid") is None
    assert "evil.com" not in mod._SOURCE_DOMAINS["jable"]


def test_player_extract_rejects_invalid_domain_and_avid():
    pytest.importorskip("flask")
    mod = _load_player_server()
    client = mod.app.test_client()

    r1 = client.get("/api/extract/WAAA-705?source=jable&domain=evil.com")
    assert r1.status_code == 400

    r2 = client.get("/api/extract/bad..avid?source=missav")
    assert r2.status_code == 400

    r3 = client.get("/proxy/evil.com@missav.ai/secret")
    assert r3.status_code == 403

    r4 = client.get("/proxy/127.0.0.1:8080%3F.missav.ai/secret")
    assert r4.status_code == 403


def test_javdb_switches_domain_on_verification_challenge(monkeypatch):
    api = JavdbAPI()
    called_urls = []

    def fake_get(url, **kwargs):
        called_urls.append(url)
        if len(called_urls) == 1:
            return SimpleNamespace(text="<title>Just a moment...</title>", status_code=403, url=url, headers={})
        return SimpleNamespace(text="<div class='movie-list'></div>", status_code=200, url=url, headers={})

    monkeypatch.setattr(api.session, "get", fake_get)
    monkeypatch.setattr("javdb_api.time.sleep", lambda *a: None)
    resp = api.get("/search?q=WAAA-705")
    assert resp.status_code == 200
    assert len(called_urls) == 2
    assert called_urls[0] != called_urls[1]


def test_jav321_magnets_returns_dict_schema():
    adapter = Jav321Adapter()
    html = (
        "<html><body><h3>标题</h3>"
        "<a href='magnet:?xt=urn:btih:1234567890abcdef'>磁力1</a>"
        "<a href='magnet:?xt=urn:btih:1234567890abcdef'>重复磁力</a>"
        "</body></html>"
    )
    detail = adapter._parse_html(html, "https://www.jav321.com/video/waaa00705", "WAAA-705")
    assert len(detail["magnets"]) == 1
    assert isinstance(detail["magnets"][0], dict)
    assert detail["magnets"][0]["magnet"].startswith("magnet:")


def test_detail_cache_rejects_corrupt_non_dict(tmp_path, monkeypatch):
    monkeypatch.setattr(detail_cache, "CACHE_DIR", tmp_path)
    detail_cache.put("javdb", "WAAA-705", {"code": "WAAA-705", "title": "ok"})
    assert detail_cache.get("javdb", "WAAA-705")["title"] == "ok"

    bad_path = detail_cache._cache_path("javdb", "BAD-001")
    bad_path.write_text('["not", "a", "dict"]', encoding="utf-8")
    assert detail_cache.get("javdb", "BAD-001") is None


def test_cookie_parser_supports_bare_session_and_pairs():
    assert Controller._parse_cookie_input_to_dict("raw_session_token_abc") == {
        "_jdb_session": "raw_session_token_abc"
    }
    assert Controller._parse_cookie_input_to_dict("_jdb_session=xyz; over18=1") == {
        "_jdb_session": "xyz",
        "over18": "1",
    }


def test_wrap_break_inserts_zero_width_space_for_long_paths():
    wrapped = Controller._wrap_break("/Volumes/homes/Download/WAAA-705.mp4")
    assert "/\u200bVolumes/\u200bhomes/" in wrapped
