"""JavBus 备用刮削源，直接解析网页，无需启动独立 Node API 服务。"""
import re
from urllib.parse import quote, urljoin, urlencode, urlsplit, parse_qs

from curl_cffi import requests

from .jav321_adapter import Jav321Adapter
from .platform import Platform
from .scrape_errors import ScrapeError, PageStructureError, validate_page
from .rate_limiter import get_limiter


class JavbusAdapter(Jav321Adapter):
    """复用通用标准格式转换、图片下载与单番号搜索接口。"""

    def __init__(self, existing_tags=None, proxies=None):
        super().__init__(existing_tags, proxies)
        self.platform = Platform.JAVBUS
        self.base_url = 'https://www.javbus.com'
        self.http.close()
        self.http = requests.Session(impersonate='chrome120')
        if proxies:
            self.http.proxies = proxies
        self.headers['Referer'] = self.base_url + '/'

    def _request_get(self, url, timeout=8, referer=None):
        get_limiter('javbus', 1.0).acquire()
        try:
            headers = dict(self.headers)
            if referer:
                headers['Referer'] = referer
            r = self.http.get(url, headers=headers, timeout=timeout)
        except requests.RequestsError as error:
            raise ScrapeError(f'JAVBUS: 网络请求失败 ({error})') from error
        validate_page(r, 'JAVBUS')
        return None if r.status_code == 404 else r

    def get_video_by_code(self, code):
        code = code.strip().upper()
        if not re.fullmatch(r'[A-Z0-9][A-Z0-9._-]*', code):
            raise ValueError('JAVBUS: 番号格式无效')
        r = self._request_get(f'{self.base_url}/{quote(code, safe="")}')
        if r is None:
            return None
        detail = self._parse_html(r.text, r.url, code)
        try:
            detail['magnets'] = self._get_magnets(r.text, r.url)
            detail['magnets_loaded'] = True
        except ScrapeError as error:
            # 磁力接口单独失败时保留已成功的影片资料，并向界面报告原因。
            detail['magnet_error'] = str(error)
        return detail

    def _get_magnets(self, html, referer):
        params = {'lang': 'zh'}
        for name in ('gid', 'uc'):
            match = re.search(r'\bvar\s+' + name + r'\s*=\s*[\"\']?(\d+)[\"\']?\s*;', html)
            if not match:
                raise PageStructureError('JAVBUS: 磁力接口参数缺失')
            params[name] = match.group(1)
        response = self._request_get(
            self.base_url + '/ajax/uncledatoolsbyajax.php?' + urlencode(params),
            referer=referer)
        if response is None:
            raise ScrapeError('JAVBUS: 磁力接口 HTTP 404')
        return self._parse_magnets(response.text)

    @staticmethod
    def _parse_magnets(html):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, 'lxml')
        magnets, seen = [], set()
        rows = soup.select('tr')
        for row in rows:
            cells = row.select('td')
            anchor = cells[0].select_one('a[href^="magnet:"]') if cells else None
            if not anchor:
                continue
            link = anchor['href']
            xt = parse_qs(urlsplit(link).query).get('xt', [])
            infohash = next((value[9:].lower() for value in xt
                             if re.fullmatch(r'urn:btih:(?:[0-9a-fA-F]{40}|[A-Za-z2-7]{32})', value)), '')
            if not infohash or infohash in seen:
                continue
            if len(cells) < 3:
                raise PageStructureError('JAVBUS: 磁力表格字段不完整')
            seen.add(infohash)
            title = anchor.get_text(' ', strip=True)
            magnets.append({'link': link, 'title': title, 'id': infohash,
                            'size': cells[1].get_text(' ', strip=True),
                            'share_date': cells[2].get_text(' ', strip=True),
                            'has_subtitle': '字幕' in cells[0].get_text(),
                            'is_hd': '高清' in cells[0].get_text()})
        if not magnets and not any(text in soup.get_text() for text in
                ('暫無', '暂无', '沒有', '没有', '無磁力', '无磁力', 'No torrents')):
            raise PageStructureError('JAVBUS: 磁力接口返回内容异常')
        return magnets

    def get_video_detail(self, video_id):
        return self.get_video_by_code(video_id)

    def search_videos(self, keyword: str, page: int = 1, max_pages: int = 1):
        """按关键词/系列前缀搜索影片列表（支持分页，免登录）。"""
        from bs4 import BeautifulSoup
        kw = str(keyword or '').strip()
        if not kw:
            return {'page': page, 'has_next': False, 'videos': []}
        encoded = quote(kw, safe='')
        url = f'{self.base_url}/search/{encoded}' if page <= 1 else f'{self.base_url}/search/{encoded}/{page}'
        r = self._request_get(url)
        if r is None:
            return {'page': page, 'has_next': False, 'videos': []}

        soup = BeautifulSoup(r.text, 'lxml')
        boxes = soup.select('a.movie-box')
        videos = []
        seen = set()
        for box in boxes:
            dates = box.select('date')
            code = dates[0].get_text(strip=True).upper() if dates else ''
            if not code:
                href = str(box.get('href') or '').rstrip('/')
                code = href.rsplit('/', 1)[-1].upper() if href else ''
            if not code or code in seen:
                continue
            seen.add(code)
            img = box.select_one('img')
            title = str(img.get('title') or '').strip() if img else ''
            videos.append({
                'video_id': code,
                'code': code,
                'title': title,
                'date': dates[1].get_text(strip=True) if len(dates) > 1 else '',
            })

        if not videos and not soup.select_one('#waterfall') and not any(
            m in soup.get_text() for m in ('沒有您要的結果', '没有您要的结果', '沒有結果', 'No Result')
        ):
            raise PageStructureError('JAVBUS: 搜索页面结构异常，无法解析结果')

        has_next = soup.select_one('ul.pagination a#next') is not None
        return {'page': page, 'has_next': has_next, 'videos': videos}

    def _parse_html(self, html, final_url, fallback_code):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, 'lxml')
        title_node = soup.select_one('.container h3')
        info = soup.select_one('.movie .info')
        if not title_node or not info:
            raise PageStructureError('JAVBUS: 页面结构异常，无法解析影片详情')
        values = {}
        for p in info.select('p'):
            header = p.select_one('.header')
            if header:
                label = header.get_text(strip=True).rstrip(':：')
                text = p.get_text(' ', strip=True)
                values[label] = text[len(header.get_text(' ', strip=True)):].strip()
        code = values.get('識別碼', '')
        if not code or code.upper() != fallback_code.upper():
            raise PageStructureError('JAVBUS: 返回的番号与请求不符，无法确认影片')

        def links(path):
            return list(dict.fromkeys(a.get_text(strip=True)
                                     for a in info.select(f'a[href*="/{path}/"]')
                                     if a.get_text(strip=True)))

        cover = soup.select_one('.movie .bigImage img')
        cover_url = urljoin(final_url, cover.get('src', '')) if cover else ''
        samples = [urljoin(final_url, a['href']) for a in
                   soup.select('#sample-waterfall a.sample-box[href]')]
        actors = links('star')
        actor_refs = [{'actor_name': a.get_text(strip=True),
                       'actor_id': a['href'].rstrip('/').rsplit('/', 1)[-1],
                       'actor_url': urljoin(final_url, a['href'])}
                      for a in info.select('a[href*="/star/"]')]
        return {
            'video_id': code, 'code': code,
            'title': title_node.get_text(' ', strip=True),
            'date': values.get('發行日期', ''),
            'maker': next(iter(links('studio')), ''),
            'studio': next(iter(links('studio')), ''),
            'series': next(iter(links('series')), ''),
            'actors': actors, 'actor_refs': actor_refs,
            'tags': links('genre'), 'cover_url': cover_url,
            'thumbnail_images': ([cover_url] if cover_url else []) + samples,
            'magnets': [], 'preview_video': '', 'source': 'javbus',
        }
