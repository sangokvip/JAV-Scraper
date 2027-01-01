from types import SimpleNamespace

import pytest

from gui.image_loader import ImageLoadWorker


@pytest.mark.parametrize('status,content_type,body,success', [
    (200, 'image/jpeg', b'image', True),
    (403, 'text/html', b'blocked', False),
    (200, 'text/html', b'verify', False),
])
def test_download_always_completes_and_reports_errors(status, content_type, body, success):
    seen_headers = []
    def get(url, **kwargs):
        seen_headers.append(kwargs['headers'])
        return SimpleNamespace(status_code=status, headers={'Content-Type': content_type}, content=body)
    worker = ImageLoadWorker('file', 'https://www.javbus.com/pics/cover/test.jpg',
                             session=SimpleNamespace(get=get), is_poster=True)
    loaded, failed, completed = [], [], []
    worker.signals.loaded.connect(lambda *args: loaded.append(args))
    worker.signals.failed.connect(lambda *args: failed.append(args))
    worker.signals.completed.connect(lambda *args: completed.append(args))
    worker.run()
    assert bool(loaded) == success
    assert bool(failed) != success
    assert completed == [('file', worker.url)]
    assert seen_headers[0]['Referer'] == 'https://www.javbus.com/'


def test_timeout_completes_and_unlocks_retry():
    def fail(*args, **kwargs):
        raise TimeoutError('timed out')
    worker = ImageLoadWorker('file', 'https://example.com/image.jpg', session=SimpleNamespace(get=fail))
    completed, failed = [], []
    worker.signals.completed.connect(lambda *args: completed.append(args))
    worker.signals.failed.connect(lambda *args: failed.append(args))
    worker.run()
    assert completed == [('file', worker.url)]
    assert 'timed out' in failed[0][2]
    from gui.controller import Controller
    dummy = SimpleNamespace(_pending_image_urls={('file', worker.url)})
    Controller.on_network_image_completed(dummy, 'file', worker.url)
    assert dummy._pending_image_urls == set()


def test_javbus_search_videos_and_worker_fallback(monkeypatch):
    from lib.javbus_adapter import JavbusAdapter
    from gui.image_loader import SearchWorker

    bus_html = """
    <div id="waterfall">
      <a class="movie-box" href="https://www.javbus.com/VDD-196">
        <img title="VDD-196 样本">
        <date>VDD-196</date><date>2026-01-01</date>
      </a>
      <a class="movie-box" href="https://www.javbus.com/VDD-195">
        <img title="VDD-195 样本">
        <date>VDD-195</date><date>2025-12-01</date>
      </a>
    </div>
    <ul class="pagination"><a id="next" href="/search/vdd/2">下一页</a></ul>
    """
    adapter = JavbusAdapter()
    monkeypatch.setattr(adapter, "_request_get", lambda url, **kw: SimpleNamespace(text=bus_html, status_code=200, url=url))
    res = adapter.search_videos("vdd", page=1)
    assert [v["code"] for v in res["videos"]] == ["VDD-196", "VDD-195"]
    assert res["has_next"] is True

    # 模拟 JAVDB 搜索失败，SearchWorker 自动降级至 JavBus 返回番号
    import javdb_api
    import lib.javbus_adapter as bus_mod
    monkeypatch.setattr(javdb_api.JavdbAPI, "search_videos", lambda self, kw, page=1: (_ for _ in ()).throw(RuntimeError("地区封锁")))
    monkeypatch.setattr(bus_mod.JavbusAdapter, "search_videos", lambda self, kw, page=1: res)
    worker = SearchWorker("vdd", page=1)
    got = []
    worker.signals.finished.connect(lambda codes, err: got.append((codes, err)))
    worker.run()
    assert got == [(["VDD-196", "VDD-195"], "")]
