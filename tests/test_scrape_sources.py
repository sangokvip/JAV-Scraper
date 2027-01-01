from types import SimpleNamespace

import pytest
import requests

from lib.scrape_errors import (
    ScrapeError, RegionBlockedError, VerificationRequiredError,
    PageStructureError, validate_page,
)
from lib.javbus_adapter import JavbusAdapter
from lib.jav321_adapter import Jav321Adapter
from lib.javdb_adapter import JavdbAdapter
from javdb_api import JavdbAPI


def response(html='', status=200, url='https://example.com/'):
    return SimpleNamespace(text=html, status_code=status, url=url)


@pytest.mark.parametrize('html,url,exception', [
    ('Due to copyright restrictions, access is prohibited.', '', RegionBlockedError),
    ('由於版權限制，本站禁止了你的網路所在國家的訪問。', '', RegionBlockedError),
    ('<title>Just a moment...</title>', '', VerificationRequiredError),
    ('<html>please verify</html>', 'https://www.javbus.com/doc/driver-verify', VerificationRequiredError),
    ('<input type="password">', '', VerificationRequiredError),
])
def test_blocked_pages_even_with_http_200(html, url, exception):
    with pytest.raises(exception):
        validate_page(response(html, url=url), 'TEST')


def test_javdb_adapter_propagates_network_error(monkeypatch):
    adapter = JavdbAdapter()
    def fail(*args, **kwargs):
        raise RuntimeError('连接超时')
    monkeypatch.setattr(adapter.api, 'get_video_by_code', fail)
    with pytest.raises(RuntimeError, match='连接超时'):
        adapter.get_video_by_code('ATID-666')


def test_javdb_search_unknown_page_is_error(monkeypatch):
    api = JavdbAPI()
    monkeypatch.setattr(api, 'get', lambda *a: response('<html>unexpected</html>'))
    with pytest.raises(PageStructureError):
        api.get_video_by_code('ATID-666')
    monkeypatch.setattr(api, 'get', lambda *a: response('<div class="movie-list"></div>'))
    assert api.get_video_by_code('ATID-666') is None


def test_jav321_timeout_is_error(monkeypatch):
    adapter = Jav321Adapter(proxies={'https': 'http://127.0.0.1:10808'})
    def timeout(*args, **kwargs):
        raise requests.Timeout('timed out')
    monkeypatch.setattr(adapter.http, 'request', timeout)
    with pytest.raises(ScrapeError, match='网络请求失败'):
        adapter.get_video_by_code('ATID-666')


BUS_DETAIL = '''<div class="container"><h3>ATID-666 影片标题</h3>
<div class="movie"><a class="bigImage"><img src="/cover.jpg"></a>
<div class="info"><p><span class="header">識別碼:</span> ATID-666</p>
<p><span class="header">發行日期:</span> 2026-01-01</p>
<p><span class="header">製作商:</span><a href="/studio/x">片商</a></p>
<p><a href="/star/a">演员</a><a href="/genre/g">分类</a></p></div></div>
<div id="sample-waterfall"><a class="sample-box" href="//pics.example.com/1.jpg"></a></div></div>'''


def test_javbus_detail_mapping_and_id_validation():
    adapter = JavbusAdapter()
    detail = adapter._parse_html(BUS_DETAIL, 'https://www.javbus.com/ATID-666', 'ATID-666')
    assert detail['code'] == 'ATID-666'
    assert detail['actors'] == ['演员']
    assert detail['tags'] == ['分类']
    assert detail['maker'] == '片商'
    assert detail['date'] == '2026-01-01'
    assert detail['thumbnail_images'] == ['https://www.javbus.com/cover.jpg', 'https://pics.example.com/1.jpg']
    with pytest.raises(PageStructureError):
        adapter._parse_html(BUS_DETAIL, 'https://www.javbus.com/ATID-666', 'AUKG-660')


@pytest.mark.parametrize('outcomes,expected', [
    ([RegionBlockedError('地区封锁'), {'code': 'ATID-666', 'title': 'test'}, None], 'scrape_success'),
    ([RegionBlockedError('地区封锁'), VerificationRequiredError('需要验证'), ScrapeError('网络请求失败')], '刮削失败'),
    ([None, None, None], '在平台中找不到番号'),
])
def test_worker_fallback_and_error_reporting(monkeypatch, outcomes, expected):
    import gui.scrape_worker as module
    calls = []
    def adapter(source, proxies):
        calls.append(source)
        outcome = outcomes[['javdb', 'javbus', 'jav321'].index(source)]
        def fetch(code):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return SimpleNamespace(get_video_by_code=fetch)
    monkeypatch.setattr(module, '_get_thread_adapter', adapter)
    monkeypatch.setattr(module.detail_cache, 'put', lambda *a: None)
    worker = module.ScrapeWorker('__virtual__:ATID-666', 'ATID-666', '/tmp', 'javdb',
                                 only_scrape=True, force_refresh=True)
    results = []
    worker.signals.finished.connect(lambda fp, status: results.append(status))
    worker.run()
    assert results and expected in results[0]
    if expected == 'scrape_success':
        assert calls == ['javdb', 'javbus']
    else:
        assert calls == ['javdb', 'javbus', 'jav321']
    if expected == '刮削失败':
        assert all(message in results[0] for message in ('地区封锁', '需要验证', '网络请求失败'))
        assert '找不到番号' not in results[0]


def test_javdb_request_detects_verification_on_http_403(monkeypatch):
    api = JavdbAPI()
    monkeypatch.setattr(api.session, 'get', lambda *a, **kw:
                        response('<title>Just a moment...</title>', status=403))
    with pytest.raises(VerificationRequiredError):
        api.get('/search?q=ATID-666')


def test_javbus_http_errors_and_missing(monkeypatch):
    adapter = JavbusAdapter()
    monkeypatch.setattr(adapter.http, 'get', lambda *a, **kw: response(status=503))
    with pytest.raises(ScrapeError, match='HTTP 503'):
        adapter.get_video_by_code('ATID-666')
    monkeypatch.setattr(adapter.http, 'get', lambda *a, **kw: response(status=404))
    assert adapter.get_video_by_code('ATID-666') is None
