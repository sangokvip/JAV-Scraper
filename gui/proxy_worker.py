"""代理连通性后台测试 Worker（直测 JAVDB 并校验反爬/地区封锁页面）。"""
import requests
from PySide6.QtCore import QObject, QRunnable, Signal

import config


class ProxyTestWorkerSignals(QObject):
    finished = Signal(bool, str)
    finished_worker = Signal(object)


class ProxyTestWorker(QRunnable):
    def __init__(self, proxy, timeout=8):
        super().__init__()
        self.proxy = proxy
        self.timeout = timeout
        self.signals = ProxyTestWorkerSignals()

    def run(self):
        from lib.scrape_errors import ScrapeError, validate_page

        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        target_url = (config.JAVDB.get('domains') or ["https://javdb.com"])[0]
        session = None
        try:
            try:
                from curl_cffi import requests as cffi_requests
                session = cffi_requests.Session(impersonate="chrome120")
                r = session.get(target_url, timeout=self.timeout, proxies=proxies)
            except ImportError:
                headers = {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
                }
                r = requests.get(target_url, timeout=self.timeout, proxies=proxies, headers=headers)
            validate_page(r, 'JAVDB', check_status=True)
            self.signals.finished.emit(True, "JAVDB 连接正常 (OK)")
        except ScrapeError as e:
            self.signals.finished.emit(False, f"目标站受限: {e}")
        except Exception as e:
            self.signals.finished.emit(False, f"连接超时/不可用: {type(e).__name__}")
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass
            self.signals.finished_worker.emit(self)
