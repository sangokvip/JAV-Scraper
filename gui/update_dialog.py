"""
软件内更新对话框与后台检查/下载 Worker。
遵循主线程安全回收规范：所有 QRunnable 均 setAutoDelete(False) 并由 finished_worker 回收。
"""
import os
import tempfile
import webbrowser
from typing import Optional

import requests
from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QVBoxLayout
)

import config
from lib.logger import get_logger
from lib.updater import (
    apply_update_and_restart,
    download_file,
    fetch_latest_release,
    parse_sha256sums,
    verify_file_sha256,
)

log = get_logger(__name__)


class UpdateCheckSignals(QObject):
    finished = Signal(dict, str, bool)  # release_info, error_msg, is_manual
    finished_worker = Signal(object)


class UpdateCheckWorker(QRunnable):
    def __init__(self, proxies: Optional[dict] = None, manual: bool = False):
        super().__init__()
        self.proxies = proxies
        self.manual = manual
        self.signals = UpdateCheckSignals()

    def run(self):
        try:
            info = fetch_latest_release(proxies=self.proxies, timeout=10)
            self.signals.finished.emit(info, "", self.manual)
        except Exception as e:
            log.warning("检查更新失败: %s", e)
            self.signals.finished.emit({}, str(e), self.manual)
        finally:
            self.signals.finished_worker.emit(self)


class UpdateDownloadSignals(QObject):
    progress = Signal(int, int)       # downloaded_bytes, total_bytes
    status = Signal(str)
    finished = Signal(str, str)       # filepath, error_msg
    finished_worker = Signal(object)


class UpdateDownloadWorker(QRunnable):
    def __init__(self, release_info: dict, proxies: Optional[dict] = None):
        super().__init__()
        self.release_info = release_info
        self.proxies = proxies
        self.is_cancelled = False
        self.signals = UpdateDownloadSignals()

    def run(self):
        try:
            url = self.release_info.get("download_url", "")
            asset_name = self.release_info.get("asset_name", "update.bin")
            if not url:
                raise RuntimeError("未找到适配当前平台的安装包下载地址")

            update_dir = os.path.join(tempfile.gettempdir(), "jav_scraper_updates")
            dest_path = os.path.join(update_dir, asset_name)

            self.signals.status.emit(f"正在下载 {asset_name} ...")
            download_file(
                url,
                dest_path,
                proxies=self.proxies,
                progress_cb=lambda d, t: self.signals.progress.emit(d, t),
                cancel_check=lambda: self.is_cancelled,
            )

            # 若 Release 附带 SHA256SUMS.txt，执行完整性校验
            checksums_url = self.release_info.get("checksums_url", "")
            if checksums_url and not self.is_cancelled:
                self.signals.status.emit("正在校验安装包完整性 (SHA-256)...")
                try:
                    r = requests.get(checksums_url, proxies=self.proxies, timeout=15)
                    if r.status_code == 200:
                        sums = parse_sha256sums(r.text)
                        expected = sums.get(asset_name)
                        if expected and not verify_file_sha256(dest_path, expected):
                            try:
                                os.remove(dest_path)
                            except OSError:
                                pass
                            raise RuntimeError("安装包 SHA-256 校验不匹配，文件可能已损坏，请重试")
                except RuntimeError:
                    raise
                except Exception as chk_err:
                    log.warning("拉取 SHA256SUMS.txt 失败，跳过校验: %s", chk_err)

            self.signals.finished.emit(dest_path, "")
        except InterruptedError:
            self.signals.finished.emit("", "cancelled")
        except Exception as e:
            log.error("下载更新包失败: %s", e)
            self.signals.finished.emit("", str(e))
        finally:
            self.signals.finished_worker.emit(self)


class UpdateDialog(QDialog):
    ignore_version_requested = Signal(str)
    quit_for_update = Signal()

    def __init__(self, release_info: dict, proxies: Optional[dict] = None, parent=None):
        super().__init__(parent)
        self.release_info = release_info
        self.proxies = proxies
        self._download_worker: Optional[UpdateDownloadWorker] = None
        self._active_workers = set()

        new_ver = release_info.get("version") or release_info.get("tag_name") or ""
        self.setWindowTitle("发现新版本")
        self.setMinimumWidth(500)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(18, 16, 18, 16)

        title = QLabel(f"发现新版本 v{new_ver}（当前 v{config.APP_VERSION}）")
        title.setStyleSheet("font-size: 15px; font-weight: bold; color: #FF5924;")
        layout.addWidget(title)

        size_bytes = release_info.get("asset_size", 0)
        size_mb = f"{size_bytes / (1024 * 1024):.1f} MB" if size_bytes > 0 else "未知大小"
        asset_name = release_info.get("asset_name") or "当前平台暂无预构建包"
        meta = QLabel(f"安装包: {asset_name}（{size_mb}）")
        meta.setStyleSheet("font-size: 12px; color: #748297; font-weight: normal;")
        meta.setWordWrap(True)
        layout.addWidget(meta)

        notes = QPlainTextEdit()
        notes.setReadOnly(True)
        notes.setMinimumHeight(150)
        notes.setPlainText(release_info.get("release_notes") or "暂无更新说明。")
        layout.addWidget(notes)

        self.lbl_status = QLabel("")
        self.lbl_status.setStyleSheet("font-size: 12px; color: #4A5465; font-weight: normal;")
        self.lbl_status.hide()
        layout.addWidget(self.lbl_status)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(10)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setStyleSheet("""
            QProgressBar {
                background-color: #F0F2F5;
                border: 1px solid #E5EAF2;
                border-radius: 5px;
            }
            QProgressBar::chunk {
                background-color: #FF5924;
                border-radius: 4px;
            }
        """)
        self.progress_bar.hide()
        layout.addWidget(self.progress_bar)

        btn_row = QHBoxLayout()
        self.btn_ignore = QPushButton("忽略此版本")
        self.btn_ignore.clicked.connect(self._on_ignore)
        btn_row.addWidget(self.btn_ignore)

        self.btn_release = QPushButton("打开发布页")
        self.btn_release.clicked.connect(self._on_open_release)
        btn_row.addWidget(self.btn_release)

        btn_row.addStretch()

        self.btn_later = QPushButton("稍后再说")
        self.btn_later.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_later)

        self.btn_update = QPushButton("立即更新")
        self.btn_update.setObjectName("OrganizeBtn")
        self.btn_update.clicked.connect(self._on_update_clicked)
        if not release_info.get("download_url"):
            self.btn_update.setEnabled(False)
            self.btn_update.setToolTip("当前平台暂无自动安装包，请点击「打开发布页」手动下载")
        btn_row.addWidget(self.btn_update)
        layout.addLayout(btn_row)

    def _on_ignore(self):
        ver = self.release_info.get("version") or self.release_info.get("tag_name") or ""
        if ver:
            self.ignore_version_requested.emit(ver)
        self.reject()

    def _on_open_release(self):
        url = self.release_info.get("html_url")
        if url:
            webbrowser.open(url)

    def _on_update_clicked(self):
        if self._download_worker is not None:
            self._download_worker.is_cancelled = True
            self.lbl_status.setText("正在取消下载...")
            self.btn_update.setEnabled(False)
            return

        self.lbl_status.show()
        self.progress_bar.show()
        self.progress_bar.setValue(0)
        self.btn_ignore.setEnabled(False)
        self.btn_later.setEnabled(False)
        self.btn_update.setText("取消下载")

        worker = UpdateDownloadWorker(self.release_info, proxies=self.proxies)
        worker.setAutoDelete(False)
        self._download_worker = worker
        self._active_workers.add(worker)

        worker.signals.status.connect(self.lbl_status.setText)
        worker.signals.progress.connect(self._on_progress)
        worker.signals.finished.connect(self._on_download_finished)
        worker.signals.finished_worker.connect(self._on_worker_destroyed)
        QThreadPool.globalInstance().start(worker)

    def _on_worker_destroyed(self, worker):
        self._active_workers.discard(worker)
        if self._download_worker is worker:
            self._download_worker = None

    def _on_progress(self, downloaded: int, total: int):
        dl_mb = downloaded / (1024 * 1024)
        if total > 0:
            pct = min(int(downloaded * 100 / total), 100)
            tot_mb = total / (1024 * 1024)
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(pct)
            self.lbl_status.setText(f"正在下载安装包... {dl_mb:.1f} MB / {tot_mb:.1f} MB ({pct}%)")
        else:
            self.progress_bar.setRange(0, 0)
            self.lbl_status.setText(f"正在下载安装包... {dl_mb:.1f} MB")

    def _on_download_finished(self, filepath: str, error_msg: str):
        self._download_worker = None
        self.btn_ignore.setEnabled(True)
        self.btn_later.setEnabled(True)
        self.btn_update.setEnabled(True)
        self.btn_update.setText("立即更新")

        if error_msg == "cancelled":
            self.lbl_status.setText("已取消下载。")
            self.progress_bar.setValue(0)
            return
        if error_msg or not filepath:
            self.lbl_status.setText(f"下载失败: {error_msg}")
            QMessageBox.warning(self, "更新失败", f"下载安装包失败：\n{error_msg}")
            return

        self.lbl_status.setText("下载完成，正在准备安装...")
        try:
            should_quit, msg = apply_update_and_restart(filepath)
        except Exception as e:
            QMessageBox.warning(self, "安装失败", f"启动更新安装失败：{e}")
            return

        if should_quit:
            self.lbl_status.setText(msg)
            self.accept()
            self.quit_for_update.emit()
        else:
            QMessageBox.information(self, "下载完成", msg)
            self.accept()

    def closeEvent(self, event):
        if self._download_worker is not None:
            self._download_worker.is_cancelled = True
        super().closeEvent(event)
