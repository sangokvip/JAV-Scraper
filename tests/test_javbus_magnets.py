from types import SimpleNamespace

import pytest
from lib.javbus_adapter import JavbusAdapter
from lib.scrape_errors import PageStructureError, ScrapeError

LINK = 'magnet:?xt=urn:btih:' + 'a' * 40 + '&dn=FPRE-239%20test'
ROW = f'<tr><td><a href="{LINK}">FPRE-239 高清 字幕</a></td><td>1.2 GB</td><td>2026-10-12</td></tr>'


def test_parse_deduplicates_and_preserves_complete_link():
    result = JavbusAdapter._parse_magnets(ROW + ROW + '<tr><td><a href="magnet:?xt=invalid">bad</a></td></tr>')
    assert len(result) == 1
    assert result[0]['link'] == LINK
    assert result[0]['size'] == '1.2 GB'
    assert result[0]['share_date'] == '2026-10-12'
    assert result[0]['has_subtitle'] and result[0]['is_hd']
    assert JavbusAdapter._parse_magnets('<tr><td>暫無磁力資訊</td></tr>') == []
    with pytest.raises(PageStructureError):
        JavbusAdapter._parse_magnets('<html>unexpected</html>')


def test_endpoint_parameters_and_referer(monkeypatch):
    adapter = JavbusAdapter()
    calls = []
    def get(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(text=ROW)
    monkeypatch.setattr(adapter, '_request_get', get)
    result = adapter._get_magnets('var gid = 123; var uc = 0;', 'https://www.javbus.com/FPRE-239')
    assert result[0]['link'] == LINK
    assert 'gid=123&uc=0' in calls[0][0]
    assert calls[0][1]['referer'] == 'https://www.javbus.com/FPRE-239'
    with pytest.raises(PageStructureError):
        adapter._get_magnets('var gid=123;', 'https://www.javbus.com/FPRE-239')


def test_magnet_failure_keeps_metadata(monkeypatch):
    from test_scrape_sources import BUS_DETAIL
    adapter = JavbusAdapter()
    monkeypatch.setattr(adapter, '_request_get', lambda *a, **kw: SimpleNamespace(text=BUS_DETAIL, url='https://www.javbus.com/ATID-666'))
    def fail(*a):
        raise ScrapeError('连接超时')
    monkeypatch.setattr(adapter, '_get_magnets', fail)
    result = adapter.get_video_by_code('ATID-666')
    assert result['code'] == 'ATID-666'
    assert result['magnet_error'] == '连接超时'
    assert not result.get('magnets_loaded')


def test_local_preview_refreshes_old_cache_and_keeps_magnets(monkeypatch):
    import gui.scrape_worker as module
    detail = {'code': 'FPRE-239', 'source': 'javbus', 'magnets_loaded': True,
              'magnets': JavbusAdapter._parse_magnets(ROW)}
    calls = []
    def adapter(source, proxies):
        calls.append(source)
        return SimpleNamespace(get_video_by_code=lambda code: detail if source == 'javbus' else None)
    monkeypatch.setattr(module, '_get_thread_adapter', adapter)
    monkeypatch.setattr(module.detail_cache, 'put', lambda *a: None)
    worker = module.ScrapeWorker('/tmp/FPRE-239.mp4', 'FPRE-239', '/tmp', 'javdb', only_scrape=True,
                                 cached_detail={'source': 'javbus', 'code': 'FPRE-239', 'magnets': []})
    seen = []
    worker.signals.preview_loaded.connect(lambda fp, data: seen.append(data))
    worker.run()
    assert calls == ['javdb', 'javbus']
    assert seen[0]['magnets'][0]['link'] == LINK
