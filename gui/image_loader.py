import requests
from urllib.parse import urlsplit
from curl_cffi import requests as browser_requests
from PySide6.QtCore import QRunnable, QObject, Signal

class ImageLoadSignals(QObject):
    loaded = Signal(str, str, bytes, bool)  # filepath, url, content, is_poster
    failed = Signal(str, str, str, bool)
    completed = Signal(str, str)
    finished_worker = Signal(object)        # worker object itself

class ImageLoadWorker(QRunnable):
    """
    后台图片异步网络下载 Worker，解耦主线程以防图片解析加载网络 I/O 阻塞 GUI 刷新。
    """
    def __init__(self, filepath: str, url: str, proxies: dict = None, session: requests.Session = None, is_poster: bool = False):
        super().__init__()
        self.filepath = filepath
        self.url = url
        self.proxies = proxies
        self.session = session
        self.is_poster = is_poster
        self.signals = ImageLoadSignals()

    def run(self):
        owned_session = None
        try:
            if self.session is None:
                owned_session = browser_requests.Session(impersonate="chrome120")
            caller = self.session if self.session is not None else owned_session
            parts = urlsplit(self.url)
            referer = f"{parts.scheme}://{parts.netloc}/"
            r = caller.get(self.url, timeout=10, proxies=self.proxies,
                           headers={"Referer": referer, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"})
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            content_type = r.headers.get('Content-Type', '').lower()
            if 'text/html' in content_type or not r.content:
                raise RuntimeError("站点返回了非图片内容，可能需要验证")
            self.signals.loaded.emit(self.filepath, self.url, r.content, self.is_poster)
        except Exception as error:
            self.signals.failed.emit(self.filepath, self.url, str(error), self.is_poster)
        finally:
            if owned_session is not None:
                owned_session.close()
            self.signals.completed.emit(self.filepath, self.url)
            self.signals.finished_worker.emit(self)

def _parse_cookie_string(cookie_string: str) -> dict:
    cookies = {}
    raw = str(cookie_string or "").strip()
    if not raw:
        return cookies
    for part in raw.split(";"):
        pair = part.strip()
        if not pair or "=" not in pair:
            continue
        key, value = pair.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key:
            cookies[key] = value
    return cookies

def _normalize_javdb_cookie_input(cookie_input: str) -> dict:
    raw = str(cookie_input or "").strip()
    if not raw:
        return {}
    parsed = _parse_cookie_string(raw)
    if not parsed:
        parsed = {"_jdb_session": raw}
    session_value = str(parsed.get("_jdb_session", "")).strip()
    if not session_value:
        return {}
    normalized = {
        "_jdb_session": session_value,
        "list_mode": "h",
        "theme": "auto",
        "over18": "1",
        "locale": "zh",
    }
    for key in ("list_mode", "theme", "over18", "locale"):
        value = str(parsed.get(key, "")).strip()
        if value:
            normalized[key] = value
    return normalized

class SearchSignals(QObject):
    finished = Signal(list, str)  # codes, error_msg
    finished_worker = Signal(object)

class SearchWorker(QRunnable):
    """
    后台搜索 Worker，防范由于网络请求延迟挂起 GUI 主线程。
    """
    def __init__(self, keyword: str, page: int, proxies: dict = None, cookie_string: str = ""):
        super().__init__()
        self.keyword = keyword
        self.page = page
        self.proxies = proxies
        self.cookie_string = cookie_string
        self.signals = SearchSignals()

    def run(self):
        try:
            errors = []
            codes = []
            seen = set()

            # 1. 优先尝试 JAVDB 搜索
            api = None
            try:
                from javdb_api import JavdbAPI
                api = JavdbAPI(proxies=self.proxies)
                if self.cookie_string:
                    cookies = _normalize_javdb_cookie_input(self.cookie_string)
                    for k, v in cookies.items():
                        api.session.cookies.set(k, v)
                res = api.search_videos(self.keyword, page=self.page)
                for v in res.get("videos", []):
                    c = str(v.get("code") or "").strip().upper()
                    if c and c not in seen:
                        seen.add(c)
                        codes.append(c)
            except Exception as e:
                errors.append(f"JAVDB: {e}")
            finally:
                if api is not None and hasattr(api, "session"):
                    try:
                        api.session.close()
                    except Exception:
                        pass

            # 2. 若 JAVDB 无结果或失败，自动降级至 JavBus 搜索（免登录）
            if not codes:
                bus = None
                try:
                    from lib.javbus_adapter import JavbusAdapter
                    bus = JavbusAdapter(proxies=self.proxies)
                    res = bus.search_videos(self.keyword, page=self.page)
                    for v in res.get("videos", []):
                        c = str(v.get("code") or "").strip().upper()
                        if c and c not in seen:
                            seen.add(c)
                            codes.append(c)
                except Exception as e:
                    errors.append(f"JAVBUS: {e}")
                finally:
                    if bus is not None and hasattr(bus, "http"):
                        try:
                            bus.http.close()
                        except Exception:
                            pass

            if codes:
                self.signals.finished.emit(codes, "")
            elif errors:
                self.signals.finished.emit([], "；".join(errors))
            else:
                self.signals.finished.emit([], "")
        finally:
            self.signals.finished_worker.emit(self)
