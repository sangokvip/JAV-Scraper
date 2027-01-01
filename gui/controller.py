import os
import json
import shutil
from typing import Optional
import config
from lib import undo_journal
from collections import OrderedDict
from PySide6.QtCore import QThreadPool, Qt, QTimer
from PySide6.QtWidgets import (
    QTableWidgetItem, QMessageBox, QFileDialog, QDialog, QVBoxLayout, 
    QHBoxLayout, QLabel, QTextEdit, QPushButton, QProgressBar, QWidget, QMenu
)
from PySide6.QtGui import QPixmap, QGuiApplication

from gui.main_window import MainWindow
from gui.scrape_worker import ScrapeWorker
from gui.proxy_worker import ProxyTestWorker
from gui.preview_helper import (
    wrap_break,
    parse_size_mb,
    parse_cookie_input_to_dict,
    build_local_title_html,
    build_detail_title_html,
)
from lib.code_extractor import extract_code
from gui.folder_cleaner import clean_empty_parent_dirs, remove_empty_dir
from gui.task_persister import (
    save_tasks_backup, load_tasks_backup,
    save_settings_backup, load_settings_backup
)
from gui.widgets import (
    SortableTableWidgetItem, PhotoDialog, ClickableLabel, ConflictResolutionDialog,
    MultiCodeInputDialog
)
from gui.image_loader import ImageLoadWorker, SearchWorker
from gui import task_status as TS

# 导入公共辅助类
from helpers.subtitle_helper import find_matching_subtitles
from helpers.player_helper import FILE_MANAGER_OPEN_LABEL
from helpers.duplicate_detector import build_organized_code_index
from helpers.player_helper import play_video, open_local_folder
from helpers.template_helper import format_target_path
from lib.logger import get_logger

log = get_logger(__name__)

# 支持的视频扩展名（导入过滤与目标目录扫描共用）
VIDEO_EXTENSIONS = ('.mp4', '.mkv', '.avi', '.wmv', '.mov', '.flv', '.rmvb')


class Controller:
    def __init__(self, view: MainWindow):
        self.view = view
        self.thread_pool = QThreadPool.globalInstance()
        
        # 专用刮削线程池。出网频率由 lib/rate_limiter 全局限速兜底，
        # 并发数只决定流水线深度（详情解析/图片下载可重叠），不放大 QPS
        self.scrape_pool = QThreadPool()
        self.scrape_pool.setMaxThreadCount(getattr(config, 'SCRAPE_CONCURRENCY', 3))
        
        # 存储所有正在排队或执行的任务文件：
        # {file_path: {"code": str, "row": int, "detail": dict, "status": str, "extra_files": list}}
        self.task_files = {}
        self.current_preview_filepath = None
        self.processed_parent_dirs = set()
        self.active_workers = set()
        self.running_scrape_workers = {}
        # LRU 缩放图片缓存：(path_or_url, w, h) -> QPixmap，超上限淘汰最久未用项
        self.pixmap_cache = OrderedDict()
        self.pixmap_cache_max = 300
        # 独立全分辨率原图缓存（上限更低，避免 300 张未缩放原图占用 ~1GB 内存）
        self.raw_pixmap_cache = OrderedDict()
        self.raw_pixmap_cache_max = 40
        self._pending_image_urls = set()  # 正在下载中的 (filepath, url)，防重复下载
        self._cleanup_prompt_showing = False

        # 备份/设置/Cookie 写盘防抖：textChanged 每键一次全量 json.dump 会拖卡 UI
        self._save_settings_timer = QTimer()
        self._save_settings_timer.setSingleShot(True)
        self._save_settings_timer.setInterval(400)
        self._save_settings_timer.timeout.connect(self._do_save_settings)
        self._save_backup_timer = QTimer()
        self._save_backup_timer.setSingleShot(True)
        self._save_backup_timer.setInterval(400)
        self._save_backup_timer.timeout.connect(self._do_save_backup)
        self._save_cookie_timer = QTimer()
        self._save_cookie_timer.setSingleShot(True)
        self._save_cookie_timer.setInterval(400)
        self._save_cookie_timer.timeout.connect(self._do_auto_save_cookie_config)
        # 退出时冲刷未落盘的防抖写入
        _app = QGuiApplication.instance()
        if _app is not None:
            _app.aboutToQuit.connect(self._flush_pending_saves)

        # 信号槽绑定
        self.view.files_dropped.connect(self.handle_files_dropped)
        self.view.btn_browse.clicked.connect(self.browse_output_dir)
        self.view.btn_clear.clicked.connect(self.clear_all_tasks)
        self.view.drop_label.clicked.connect(self.import_files_manually)
        self.view.btn_import_dir.clicked.connect(self.import_dir_manually)
        self.view.btn_add_code.clicked.connect(self.add_code_manually)
        self.view.btn_settings.clicked.connect(self.open_settings_dialog)
        self.view.confirm_close_callback = self._confirm_close
        self.view.btn_start.clicked.connect(self.start_scraping)
        self.view.btn_organize.clicked.connect(self.start_organizing)
        self.view.btn_test_proxy.clicked.connect(self.test_proxy_connection)
        self.view.table.itemSelectionChanged.connect(self.handle_selection_changed)
        self.view.table.itemChanged.connect(self.handle_cell_changed)
        self.view.btn_save_cookie.clicked.connect(self.save_cookie_config)
        self.view.btn_remove_selected.clicked.connect(self.remove_selected_task)
        self.view.btn_retry_failed.clicked.connect(self.retry_failed_tasks)
        self.view.table.delete_pressed.connect(self.remove_selected_task)
        self.view.table.cellDoubleClicked.connect(self.handle_cell_double_clicked)
        
        # 搜索过滤联动信号
        self.view.search_input.textChanged.connect(self.apply_task_filter)
        self.view.filter_group.buttonClicked.connect(self.apply_task_filter)

        # 自动配置自动保存机制
        self.view.path_input.textChanged.connect(self.save_settings)
        self.view.tmpl_input.textChanged.connect(self.save_settings)
        self.view.chk_download_samples.toggled.connect(self.save_settings)
        self.view.chk_subtitle_tag.toggled.connect(self.save_settings)
        self.view.chk_custom_proxy.toggled.connect(self.save_settings)
        self.view.proxy_input.textChanged.connect(self.save_settings)

        # 右键上下文菜单
        self.view.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.table.customContextMenuRequested.connect(self.show_table_context_menu)

        # 加载 Cookie & 配置 & 任务
        self.load_cookie_config()
        self.view.cookie_input.textChanged.connect(self.auto_save_cookie_config)
        self.load_settings()
        self.restore_backup_tasks()

        # 启动后延迟 2.5 秒静默检查新版本（不阻塞主界面加载）
        if self.app_settings.get("auto_check_update", True):
            QTimer.singleShot(2500, lambda: self.check_for_updates(manual=False))

    def save_backup(self):
        """防抖：400ms 内多次调用只落盘一次"""
        self._save_backup_timer.start()

    def _do_save_backup(self):
        save_tasks_backup(self.task_files)

    def _cache_pixmap(self, key, pix):
        """写入 LRU 缓存并按上限淘汰"""
        cache = self.pixmap_cache
        if key in cache:
            cache.move_to_end(key)
        cache[key] = pix
        while len(cache) > self.pixmap_cache_max:
            cache.popitem(last=False)

    def _set_status_cell(self, row: int, text: str):
        """统一更新状态列：始终保持只读、附加完整悬停提示并自适应行高。"""
        if row < 0 or row >= self.view.table.rowCount():
            return
        item = QTableWidgetItem(text)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        item.setToolTip(text)
        self.view.table.setItem(row, 3, item)
        self.view.table.resizeRowToContents(row)

    @staticmethod
    def _wrap_break(text: str) -> str:
        return wrap_break(text)

    def _refresh_preview_if_selected(self, filepath: str):
        """若目标任务正是当前选中行，立即同步刷新右侧详情面板。"""
        info = self.task_files.get(filepath)
        if not info:
            return
        row = info.get("row", -1)
        current_row = self.view.table.currentRow()
        if current_row < 0:
            selected_ranges = self.view.table.selectedRanges()
            if selected_ranges:
                current_row = selected_ranges[0].topRow()
        if row >= 0 and row == current_row:
            self._render_task_preview(filepath, info)

    def _render_task_preview(self, filepath: str, info: dict):
        detail = info.get("detail")
        if detail:
            is_success = TS.is_success(info.get("status", ""))
            self.show_preview_details(detail, filepath, loaded_local=is_success)
        else:
            self.reset_preview_panel()
            self.current_preview_filepath = filepath
            self.view.lbl_info_title.setText(build_local_title_html(filepath))
            status_display = info.get("progress_text") or TS.display_text(info.get("status", ""))
            self.view.lbl_info_details.setText(
                f"当前状态: {wrap_break(status_display)}\n完整路径: {wrap_break(filepath)}"
            )

    def _start_image_worker(self, filepath, url, is_poster):
        """去重启动图片下载：同一 (filepath, url) 只允许一个在途 worker"""
        if (filepath, url) in self._pending_image_urls:
            return
        self._pending_image_urls.add((filepath, url))
        proxies = self.get_active_proxies()
        worker = ImageLoadWorker(filepath, url, proxies, is_poster=is_poster)
        worker.setAutoDelete(False)
        worker.signals.loaded.connect(self.on_network_image_loaded)
        worker.signals.failed.connect(self.on_network_image_failed)
        worker.signals.completed.connect(self.on_network_image_completed)
        worker.signals.finished_worker.connect(self.on_worker_destroyed)
        self.active_workers.add(worker)
        self.thread_pool.start(worker)

    def _cache_raw_pixmap(self, key, pix):
        """写入原图 LRU 缓存并按低上限淘汰，控制内存占用"""
        cache = self.raw_pixmap_cache
        if key in cache:
            cache.move_to_end(key)
        cache[key] = pix
        while len(cache) > self.raw_pixmap_cache_max:
            cache.popitem(last=False)

    def _flush_pending_saves(self):
        if self._save_settings_timer.isActive():
            self._save_settings_timer.stop()
            self._do_save_settings()
        if self._save_backup_timer.isActive():
            self._save_backup_timer.stop()
            self._do_save_backup()
        if self._save_cookie_timer.isActive():
            self._save_cookie_timer.stop()
            self._do_auto_save_cookie_config()

    def restore_backup_tasks(self):
        restored = load_tasks_backup()
        if not restored:
            self.view.update_empty_placeholder_visibility(True)
            return

        self.view.update_empty_placeholder_visibility(False)
        self.view.table.setRowCount(0)
        
        sorted_tasks = sorted(restored.items(), key=lambda x: x[1].get("row", 0))
        
        for filepath, info in sorted_tasks:
            row = self.view.table.rowCount()
            self.view.table.insertRow(row)

            info["row"] = row

            id_item = QTableWidgetItem(f"{row + 1:02d}")
            id_item.setFlags(id_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.view.table.setItem(row, 0, id_item)

            extra_count = len(info.get("extra_files", []))
            if filepath.startswith("__virtual__"):
                name_text = "[无本地视频: 仅刮削元数据]"
            elif extra_count > 0:
                name_text = f"[多分段] {os.path.basename(filepath)} (+{extra_count}个文件)"
            else:
                name_text = os.path.basename(filepath)
                
            name_item = QTableWidgetItem(name_text)
            name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            name_item.setToolTip(filepath)
            self.view.table.setItem(row, 1, name_item)

            code_item = QTableWidgetItem(info.get("code", ""))
            self.view.table.setItem(row, 2, code_item)

            status_text = info.get("status", TS.WAITING)
            if TS.is_running(status_text):
                status_text = TS.WAITING
                info["status"] = TS.WAITING
            self._set_status_cell(row, TS.display_text(status_text))

            self.task_files[filepath] = info

        if self.view.table.rowCount() > 0:
            self.view.table.selectRow(0)
        self.apply_task_filter()

    def handle_files_dropped(self, paths: list):
        valid_extensions = VIDEO_EXTENSIONS
        all_files = []
        
        for path in paths:
            if os.path.isdir(path):
                for root, _, files in os.walk(path):
                    for file in files:
                        if file.lower().endswith(valid_extensions):
                            all_files.append(os.path.join(root, file))
            elif os.path.isfile(path) and path.lower().endswith(valid_extensions):
                all_files.append(path)

        # 智能多 CD 番号分组算法
        grouped_files = {}
        ungrouped_files = []

        for file_path in all_files:
            # 避开已经在任务列表里的主文件或额外分段文件
            if file_path in self.task_files:
                continue
            is_already_extra = False
            for info in self.task_files.values():
                if file_path in info.get("extra_files", []):
                    is_already_extra = True
                    break
            if is_already_extra:
                continue

            code = extract_code(os.path.basename(file_path)) or ""
            if code:
                code_upper = code.strip().upper()
                grouped_files.setdefault(code_upper, []).append(file_path)
            else:
                ungrouped_files.append(file_path)

        added_primary_files = []
        # 无输出路径时不会启动刮削，状态必须如实标"等待中"，否则任务卡死
        initial_status = TS.SCRAPING if self.view.path_input.text().strip() else TS.WAITING

        # 1. 导入有号码的影片分组
        for code, file_list in grouped_files.items():
            # 检查当前任务列表中是否已有该番号（排除虚拟任务，避免真实视频被挂到虚拟任务下跳过整理）
            existing_primary_path = None
            for fp, info in self.task_files.items():
                if not fp.startswith("__virtual__:") and info.get("code") == code:
                    existing_primary_path = fp
                    break

            if existing_primary_path:
                # 累加到现有任务的分段中
                info = self.task_files[existing_primary_path]
                for f in file_list:
                    if f != existing_primary_path and f not in info["extra_files"]:
                        info["extra_files"].append(f)
                # 更新 UI 的原文件名显示
                row = info["row"]
                extra_count = len(info["extra_files"])
                name_text = f"[多分段] {os.path.basename(existing_primary_path)} (+{extra_count}个文件)"
                name_item = self.view.table.item(row, 1)
                if name_item:
                    name_item.setText(name_text)
                    name_item.setToolTip(existing_primary_path)
            else:
                # 创建新组合任务
                file_list.sort()
                primary_path = file_list[0]
                extra_files = file_list[1:]
                
                row = self.view.table.rowCount()
                self.view.table.insertRow(row)

                id_item = QTableWidgetItem(f"{row + 1:02d}")
                id_item.setFlags(id_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.view.table.setItem(row, 0, id_item)

                extra_count = len(extra_files)
                name_text = f"[多分段] {os.path.basename(primary_path)} (+{extra_count}个文件)" if extra_count > 0 else os.path.basename(primary_path)
                name_item = QTableWidgetItem(name_text)
                name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                name_item.setToolTip(primary_path)
                self.view.table.setItem(row, 1, name_item)

                code_item = QTableWidgetItem(code)
                self.view.table.setItem(row, 2, code_item)

                self._set_status_cell(row, initial_status)

                self.task_files[primary_path] = {
                    "code": code,
                    "row": row,
                    "detail": None,
                    "status": initial_status,
                    "extra_files": extra_files
                }
                added_primary_files.append(primary_path)

        # 2. 导入无号码的普通影片
        for file_path in ungrouped_files:
            row = self.view.table.rowCount()
            self.view.table.insertRow(row)

            id_item = QTableWidgetItem(f"{row + 1:02d}")
            id_item.setFlags(id_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.view.table.setItem(row, 0, id_item)

            name_item = QTableWidgetItem(os.path.basename(file_path))
            name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            name_item.setToolTip(file_path)
            self.view.table.setItem(row, 1, name_item)

            code_item = QTableWidgetItem("")
            self.view.table.setItem(row, 2, code_item)

            self._set_status_cell(row, TS.CODE_MISSING)

            self.task_files[file_path] = {
                "code": "",
                "row": row,
                "detail": None,
                "status": TS.CODE_MISSING,
                "extra_files": []
            }

        # 自动触发多线程刮削
        if added_primary_files:
            first_info = self.task_files[added_primary_files[0]]
            self.view.table.selectRow(first_info["row"])

            output_dir = self.view.path_input.text().strip()
            if output_dir:
                proxies = self.get_active_proxies()
                for fp in added_primary_files:
                    worker = ScrapeWorker(fp, self.task_files[fp]["code"], output_dir, "javdb", proxies, only_scrape=True)
                    self.start_worker(worker)

        self.save_backup()
        self.view.update_empty_placeholder_visibility(len(self.task_files) == 0)
        self.apply_task_filter()

    def import_files_manually(self):
        video_filters = "视频文件 (*.mp4 *.mkv *.avi *.wmv *.mov *.flv *.rmvb)"
        files, _ = QFileDialog.getOpenFileNames(self.view, "选择视频文件", "", video_filters)
        if files:
            self.handle_files_dropped(files)

    def import_dir_manually(self):
        dir_path = QFileDialog.getExistingDirectory(self.view, "选择视频文件夹")
        if dir_path:
            self.handle_files_dropped([dir_path])

    def add_code_manually(self):
        dialog = MultiCodeInputDialog(self.view)
        
        # 绑定搜索请求到主控制器的后台线程查询
        dialog.search_requested.connect(lambda keyword, page: self.handle_dialog_search(keyword, page, dialog))
        
        if dialog.exec() == QDialog.DialogCode.Accepted:
            codes = dialog.get_entered_codes()
            if not codes:
                return
            output_dir = self.view.path_input.text().strip()
            proxies = self.get_active_proxies()
            added_any = False
            first_row = None
            initial_status = TS.SCRAPING if output_dir else TS.WAITING

            for code in codes:
                virtual_path = f"__virtual__:{code}"
                if virtual_path in self.task_files:
                    continue
                row = self.view.table.rowCount()
                self.view.table.insertRow(row)
                if first_row is None:
                    first_row = row
                id_item = QTableWidgetItem(f"{row + 1:02d}")
                id_item.setFlags(id_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.view.table.setItem(row, 0, id_item)
                name_item = QTableWidgetItem("[无本地视频: 仅刮削元数据]")
                name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                name_item.setToolTip(virtual_path)
                self.view.table.setItem(row, 1, name_item)
                code_item = QTableWidgetItem(code)
                self.view.table.setItem(row, 2, code_item)
                self._set_status_cell(row, initial_status)

                self.task_files[virtual_path] = {
                    "code": code,
                    "row": row,
                    "detail": None,
                    "status": initial_status,
                    "extra_files": []
                }
                if output_dir:
                    worker = ScrapeWorker(virtual_path, code, output_dir, "javdb", proxies, only_scrape=True)
                    self.start_worker(worker)
                added_any = True
            if added_any:
                if first_row is not None:
                    self.view.table.selectRow(first_row)
                self.save_backup()
                self.view.update_empty_placeholder_visibility(False)
                self.apply_task_filter()

    def handle_dialog_search(self, keyword: str, page: int, dialog):
        dialog.set_search_loading(True)
        proxies = self.get_active_proxies()
        cookie_string = self.view.cookie_input.text().strip()
        worker = SearchWorker(keyword, page, proxies, cookie_string)
        
        # 禁用后台线程自动析构，并加入强引用集合中以防意外垃圾回收
        worker.setAutoDelete(False)
        self.active_workers.add(worker)
        
        def on_search_finished(codes, error_msg):
            try:
                import shiboken6
                if not shiboken6.isValid(dialog):
                    return
            except Exception:
                pass
            try:
                dialog.set_search_loading(False)
                if error_msg:
                    dialog.lbl_search_status.setText(f"搜索失败: {error_msg}")
                    dialog.lbl_search_status.setStyleSheet("color: #FF453A; font-weight: bold; background-color: transparent;")
                else:
                    dialog.add_searched_codes(codes)
            except RuntimeError:
                return
                
        worker.signals.finished.connect(on_search_finished)
        worker.signals.finished_worker.connect(self.on_worker_destroyed)
        self.thread_pool.start(worker)

    def handle_cell_changed(self, item):
        if item.column() == 2:
            row = item.row()
            new_code = None
            old_code = None
            target_fp = self._fp_by_row(row)
            if target_fp:
                old_code = self.task_files[target_fp].get("code")
                new_code = item.text().strip().upper()
                self.view.table.blockSignals(True)
                item.setText(new_code)
                self.view.table.blockSignals(False)
                self.task_files[target_fp]["code"] = new_code
                if new_code != old_code:
                    self.task_files[target_fp]["detail"] = None
                    if target_fp in self.running_scrape_workers:
                        self._detach_worker(self.running_scrape_workers.pop(target_fp))

            if target_fp and new_code:
                info = self.task_files[target_fp]
                output_dir = self.view.path_input.text().strip()
                new_status = TS.SCRAPING if output_dir else TS.WAITING
                info["status"] = new_status
                self._set_status_cell(row, new_status)
                self._refresh_preview_if_selected(target_fp)
                self.save_backup()

                if output_dir:
                    proxies = self.get_active_proxies()
                    worker = ScrapeWorker(target_fp, new_code, output_dir, "javdb", proxies, only_scrape=True)
                    self.start_worker(worker)
            elif target_fp:
                info = self.task_files[target_fp]
                info["status"] = TS.CODE_MISSING
                self._set_status_cell(row, TS.CODE_MISSING)
                self._refresh_preview_if_selected(target_fp)
                self.save_backup()
            self.apply_task_filter()

    def handle_cell_double_clicked(self, row, column):
        # 排除“识别番号”编辑列。其他列双击则调用视频播放
        if column != 2:
            filepath = self._fp_by_row(row)
            if filepath:
                self.play_task_video(filepath)

    def apply_task_filter(self):
        """
        实时过滤算法，实现搜索输入框和状态药丸的交集隐显过滤。
        """
        search_txt = self.view.search_input.text().strip().upper()
        filter_id = self.view.filter_group.checkedId()
        
        visible_row_count = 0
        
        for fp, info in self.task_files.items():
            row = info["row"]
            code = info["code"].upper()
            filename = os.path.basename(fp).upper()
            status = info["status"]
            
            # 搜索框匹配
            matches_search = (not search_txt) or (search_txt in code) or (search_txt in filename)
            
            # 分类过滤匹配
            matches_filter = True
            if filter_id == 1:    # 待整理（已取消的任务可重跑，归入此类）
                matches_filter = status in TS.PENDING_STATES
            elif filter_id == 2:  # 进行中
                matches_filter = TS.is_running(status)
            elif filter_id == 3:  # 已成功
                matches_filter = TS.is_success(status)
            elif filter_id == 4:  # 失败项
                matches_filter = TS.is_failed(status)
                
            is_visible = matches_search and matches_filter
            self.view.table.setRowHidden(row, not is_visible)
            if is_visible:
                visible_row_count += 1
                
        # 更新列表是否为空占位盘
        is_empty = len(self.task_files) == 0
        self.view.update_empty_placeholder_visibility(is_empty)

    def browse_output_dir(self):
        dir_path = QFileDialog.getExistingDirectory(self.view, "选择保存目标文件夹")
        if dir_path:
            abs_path = os.path.abspath(dir_path)
            self.view.path_input.blockSignals(True)
            self.view.path_input.setText(abs_path)
            self.view.path_input.setCursorPosition(0)
            self.view.path_input.blockSignals(False)
            self.save_settings()

    def save_settings(self):
        """防抖：输入框每键触发，400ms 静默后才真正写盘"""
        self._save_settings_timer.start()

    def _do_save_settings(self):
        settings = {
            "output_dir": self.view.path_input.text().strip(),
            "rename_template": self.view.tmpl_input.text().strip(),
            "download_samples": self.view.chk_download_samples.isChecked(),
            "write_subtitle_tag": self.view.chk_subtitle_tag.isChecked(),
            "custom_proxy": self.view.chk_custom_proxy.isChecked(),
            "proxy_url": self.view.proxy_input.text().strip()
        }
        settings.update(self.app_settings)
        save_settings_backup(settings)

    def open_settings_dialog(self):
        from gui.settings_dialog import SettingsDialog
        dialog = SettingsDialog(self.view, self.app_settings)
        dialog.check_update_requested.connect(lambda: self.check_for_updates(manual=True))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.app_settings.update(dialog.values())
            self._apply_app_settings()
            self._do_save_settings()

    def check_for_updates(self, manual: bool = False):
        """后台检查 GitHub Release 最新版本。"""
        from gui.update_dialog import UpdateCheckWorker
        proxies = self.get_active_proxies()
        worker = UpdateCheckWorker(proxies=proxies, manual=manual)
        worker.setAutoDelete(False)
        self.active_workers.add(worker)
        worker.signals.finished.connect(self._on_update_check_finished)
        worker.signals.finished_worker.connect(self.on_worker_destroyed)
        self.thread_pool.start(worker)

    def _on_update_check_finished(self, release_info: dict, error_msg: str, manual: bool):
        from lib.updater import is_newer_version
        from gui.update_dialog import UpdateDialog

        if error_msg or not release_info:
            if manual:
                QMessageBox.warning(self.view, "检查更新失败", f"无法连接到 GitHub 检查更新：\n{error_msg}")
            return

        latest_ver = release_info.get("version") or release_info.get("tag_name") or ""
        if not is_newer_version(latest_ver, config.APP_VERSION):
            if manual:
                QMessageBox.information(
                    self.view, "已是最新版本",
                    f"当前版本 v{config.APP_VERSION} 已经是最新版本。"
                )
            return

        ignored = str(self.app_settings.get("ignored_update_version") or "").strip()
        if not manual and ignored and ignored == latest_ver:
            return

        dlg = UpdateDialog(release_info, proxies=self.get_active_proxies(), parent=self.view)
        dlg.ignore_version_requested.connect(self._ignore_update_version)
        dlg.quit_for_update.connect(self._quit_for_update)
        dlg.exec()

    def _ignore_update_version(self, version: str):
        self.app_settings["ignored_update_version"] = version
        self._do_save_settings()

    def _quit_for_update(self):
        """更新脚本已启动，平滑停止后台任务并退出当前应用以完成覆盖重启。"""
        from PySide6.QtWidgets import QApplication
        for _fp, worker in list(self.running_scrape_workers.items()):
            self._detach_worker(worker)
        self.running_scrape_workers.clear()
        self.scrape_pool.clear()
        self.scrape_pool.waitForDone(1500)
        self._flush_pending_saves()
        self.view.confirm_close_callback = None
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _apply_app_settings(self):
        """把面板设置应用到运行时（并发池 / 全局限速器）"""
        concurrency = int(self.app_settings.get("scrape_concurrency", 3))
        self.scrape_pool.setMaxThreadCount(max(1, min(concurrency, 8)))

        interval = float(self.app_settings.get("rate_limit_interval", 1.0))
        config.JAVDB['rate_limit_interval'] = interval
        from lib.rate_limiter import get_limiter
        get_limiter('javdb', interval).min_interval = interval

    def load_settings(self):
        settings = load_settings_backup()
        # 设置面板项（独立于主窗口输入框的运行时配置）
        self.app_settings = {
            "scrape_concurrency": settings.get("scrape_concurrency", 3),
            "rate_limit_interval": settings.get("rate_limit_interval", 1.0),
            "custom_player_path": settings.get("custom_player_path", ""),
            "auto_check_update": settings.get("auto_check_update", True),
            "ignored_update_version": settings.get("ignored_update_version", ""),
        }
        self._apply_app_settings()
        self.view.path_input.blockSignals(True)
        self.view.path_input.setText(settings.get("output_dir", str(config.OUTPUT_DIR['root'])))
        self.view.path_input.setCursorPosition(0)
        self.view.path_input.blockSignals(False)
        self.view.tmpl_input.setText(settings.get("rename_template", "{actor}/{[code]} {title}"))
        self.view.chk_download_samples.setChecked(settings.get("download_samples", True))
        self.view.chk_subtitle_tag.setChecked(settings.get("write_subtitle_tag", True))
        self.view.chk_custom_proxy.setChecked(settings.get("custom_proxy", False))
        self.view.proxy_input.setText(settings.get("proxy_url", "http://127.0.0.1:10808"))

    def get_active_proxies(self) -> Optional[dict]:
        if self.view.chk_custom_proxy.isChecked():
            proxy = self.view.proxy_input.text().strip()
            return {"http": proxy, "https": proxy} if proxy else None
        return None

    def _confirm_close(self) -> bool:
        """窗口关闭前拦截：任务进行中需用户二次确认；确认退出后取消后台任务并等待收尾。"""
        running = sum(1 for info in self.task_files.values()
                      if TS.is_running(info.get("status", "")))
        if running:
            reply = QMessageBox.question(
                self.view, "任务进行中",
                f"仍有 {running} 个任务正在执行，强行退出可能留下未完成的文件。\n确定退出吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                return False

        for _fp, worker in list(self.running_scrape_workers.items()):
            self._detach_worker(worker)
        self.running_scrape_workers.clear()
        self.scrape_pool.clear()
        self.scrape_pool.waitForDone(2000)
        self._flush_pending_saves()
        return True

    def _fp_by_row(self, row):
        """按表格行号反查任务 filepath，找不到返回 None"""
        for fp, info in self.task_files.items():
            if info["row"] == row:
                return fp
        return None

    def _detach_worker(self, worker):
        """
        取消 worker 并断开 UI 相关信号。
        finished_worker 保持连接：on_worker_destroyed 靠它把对象从
        active_workers 移除，断开会导致被取消的 worker 永久泄漏。
        """
        worker.is_cancelled = True
        try:
            worker.signals.started.disconnect()
            worker.signals.progress.disconnect()
            worker.signals.preview_loaded.disconnect()
            worker.signals.finished.disconnect()
        except Exception:
            pass

    def start_worker(self, worker):
        fp = worker.file_path
        if fp in self.running_scrape_workers:
            old_worker = self.running_scrape_workers[fp]
            self._detach_worker(old_worker)
            self.running_scrape_workers.pop(fp, None)

        worker.setAutoDelete(False)
        worker.signals.started.connect(self.on_worker_started)
        worker.signals.progress.connect(self.on_worker_progress)
        worker.signals.preview_loaded.connect(self.on_worker_preview_loaded)
        worker.signals.finished.connect(self.on_worker_finished)
        worker.signals.finished_worker.connect(self.on_worker_destroyed)
        self.active_workers.add(worker)
        self.running_scrape_workers[fp] = worker
        self.scrape_pool.start(worker)

    def clear_all_tasks(self):
        # 立即取消所有运行中的 worker 并断开信号连接
        for fp, worker in list(self.running_scrape_workers.items()):
            self._detach_worker(worker)
        self.running_scrape_workers.clear()

        self.view.table.setRowCount(0)
        self.task_files.clear()
        self.pixmap_cache.clear()
        self.raw_pixmap_cache.clear()
        self._pending_image_urls.clear()
        self.processed_parent_dirs.clear()
        self.current_preview_filepath = None
        self.reset_preview_panel()
        self.save_backup()
        self.view.update_empty_placeholder_visibility(True)

    def remove_selected_task(self):
        selected_rows = set()
        for range_obj in self.view.table.selectedRanges():
            for r in range(range_obj.topRow(), range_obj.bottomRow() + 1):
                if not self.view.table.isRowHidden(r):
                    selected_rows.add(r)
                
        if not selected_rows:
            return
            
        sorted_rows = sorted(list(selected_rows), reverse=True)
        
        for row in sorted_rows:
            target_fp = self._fp_by_row(row)

            if target_fp:
                if target_fp in self.running_scrape_workers:
                    self._detach_worker(self.running_scrape_workers[target_fp])
                    self.running_scrape_workers.pop(target_fp, None)

                if target_fp in self.task_files:
                    del self.task_files[target_fp]
                self.view.table.removeRow(row)
                
                # 整理后续 row 索引偏移
                for fp, info in self.task_files.items():
                    if info["row"] > row:
                        info["row"] -= 1

        for r in range(self.view.table.rowCount()):
            id_item = self.view.table.item(r, 0)
            if id_item:
                id_item.setText(f"{r + 1:02d}")

        # 删除完成后，若当前预览项已不在任务列表中（含列表已清空的情况），则重置右侧面板
        if self.current_preview_filepath not in self.task_files:
            self.reset_preview_panel()
            self.current_preview_filepath = None
            
        self.save_backup()
        self.apply_task_filter()

    def show_table_context_menu(self, pos):
        item = self.view.table.itemAt(pos)
        if not item:
            return
            
        row = item.row()
        selected_rows = set()
        for range_obj in self.view.table.selectedRanges():
            for r in range(range_obj.topRow(), range_obj.bottomRow() + 1):
                if not self.view.table.isRowHidden(r):
                    selected_rows.add(r)
                
        if row not in selected_rows:
            self.view.table.selectRow(row)
            selected_rows = {row}
            
        selected_fps = []
        for r in selected_rows:
            for fp, info in self.task_files.items():
                if info["row"] == r:
                    selected_fps.append(fp)
                    break
                    
        if not selected_fps:
            return
            
        count = len(selected_fps)
        menu = QMenu(self.view)
        
        # 菜单的美化白金橙样式
        menu.setStyleSheet("""
            QMenu {
                background-color: #FFFFFF;
                border: 1px solid #E5EAF2;
                border-radius: 8px;
                padding: 4px;
            }
            QMenu::item {
                background-color: transparent;
                padding: 6px 20px;
                color: #1A1C2E;
                font-size: 12px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: rgba(255, 89, 36, 0.08);
                color: #FF5924;
            }
            QMenu::item:disabled {
                color: #C0C4CC;
            }
        """)
        
        # 单/多影片的整理控制
        if count > 1:
            action_scrape = menu.addAction(f"仅刮削选中的影片 ({count}部)")
            action_organize = menu.addAction(f"仅整理选中的影片 ({count}部)")
            menu.addSeparator()
            action_remove = menu.addAction(f"从列表中移除选中的影片 ({count}部)")
        else:
            action_scrape = menu.addAction("仅刮削此影片")
            action_organize = menu.addAction("仅整理此影片")
            # 引入直接播放
            filepath = selected_fps[0]
            is_organized = TS.is_success(self.task_files[filepath]["status"])
            
            action_play = menu.addAction("播放归档影片")
            action_open = menu.addAction(FILE_MANAGER_OPEN_LABEL)
            action_play.setEnabled(is_organized)
            action_open.setEnabled(is_organized)

            action_undo = menu.addAction("撤销整理 (移回原位置)")
            action_undo.setEnabled(
                is_organized and undo_journal.load(self.task_files[filepath]["code"]) is not None)

            action_online = menu.addAction("在线试看 (流媒体)")
            action_online.setEnabled(bool(self.task_files[filepath]["code"]))

            menu.addSeparator()
            action_remove = menu.addAction("从列表中移除")
            
        any_has_code = any(self.task_files[fp]["code"] for fp in selected_fps)
        any_running = any(TS.is_running(self.task_files[fp]["status"]) for fp in selected_fps)
        
        if not any_has_code or any_running:
            action_scrape.setEnabled(False)
            action_organize.setEnabled(False)
            
        global_pos = self.view.table.viewport().mapToGlobal(pos)
        selected_action = menu.exec(global_pos)
        
        if selected_action == action_scrape:
            self.scrape_multiple_tasks(selected_fps)
        elif selected_action == action_organize:
            self.organize_multiple_tasks(selected_fps)
        elif selected_action == action_remove:
            self.remove_selected_task()
        elif count == 1 and selected_action == action_play:
            self.play_task_video(selected_fps[0])
        elif count == 1 and selected_action == action_open:
            self.open_task_folder(selected_fps[0])
        elif count == 1 and selected_action == action_undo:
            self.undo_organize(selected_fps[0])
        elif count == 1 and selected_action == action_online:
            self.open_online_preview(selected_fps[0])

    def open_online_preview(self, filepath):
        """启动本地播放服务并在浏览器打开在线试看页（自动填入番号）。"""
        info = self.task_files.get(filepath)
        if not info or not info["code"]:
            return
        try:
            from gui.player_service import ensure_server
            proxy_url = None
            if self.view.chk_custom_proxy.isChecked():
                proxy_url = self.view.proxy_input.text().strip() or None
            port = ensure_server(proxy_url)
        except Exception as e:
            QMessageBox.warning(
                self.view, "在线试看不可用",
                f"本地播放服务启动失败：{e}\n\n源码运行请先安装 flask：pip install flask")
            return
        import webbrowser
        from urllib.parse import quote
        webbrowser.open(f"http://127.0.0.1:{port}/?code={quote(info['code'], safe='')}")

    def undo_organize(self, filepath):
        """按整理日志回滚：文件移回原位置，删除生成的元数据，状态退回已刮削。"""
        info = self.task_files.get(filepath)
        if not info or not info["code"]:
            return
        journal = undo_journal.load(info["code"])
        if not journal:
            QMessageBox.information(self.view, "提示", "没有该影片的整理日志，无法撤销。")
            return

        moves = journal.get("moves", [])
        target_folder = journal.get("target_folder", "")
        reply = QMessageBox.question(
            self.view, "撤销整理",
            f"将把 {len(moves)} 个文件移回整理前的位置，并删除生成的 NFO/封面/剧照。\n"
            f"归档目录：{target_folder}\n确定撤销吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return

        errors = []
        # 1. 文件移回原位置（倒序回放）
        for src, dst in reversed(moves):
            try:
                if not os.path.exists(dst):
                    continue  # 归档后被外部移动/删除，跳过
                if os.path.exists(src):
                    errors.append(f"原位置已被占用: {src}")
                    continue
                os.makedirs(os.path.dirname(src), exist_ok=True)
                shutil.move(dst, src)
            except Exception as e:
                errors.append(f"{os.path.basename(dst)}: {e}")

        # 2. 删除本工具生成的元数据（只删已知产物，不碰其他文件）
        if target_folder and os.path.isdir(target_folder):
            for name in (f"{info['code']}.nfo", "poster.jpg", "fanart.jpg"):
                try:
                    p = os.path.join(target_folder, name)
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass
            extrafanart = os.path.join(target_folder, "extrafanart")
            if os.path.isdir(extrafanart):
                try:
                    for f in os.listdir(extrafanart):
                        if f.startswith("fanart") and f.endswith(".jpg"):
                            os.remove(os.path.join(extrafanart, f))
                    os.rmdir(extrafanart)  # 非空自动失败，不误删
                except OSError:
                    pass
            # 3. 归档目录与演员父目录若已空则移除
            try:
                os.rmdir(target_folder)
                parent = os.path.dirname(target_folder)
                output_dir = self.view.path_input.text().strip()
                if parent and os.path.abspath(parent) != os.path.abspath(output_dir):
                    os.rmdir(parent)
            except OSError:
                pass

        if not errors:
            undo_journal.delete(info["code"])
        info["status"] = TS.SCRAPED
        row = info.get("row", -1)
        if 0 <= row < self.view.table.rowCount():
            self._set_status_cell(row, TS.SCRAPED)
        self._refresh_preview_if_selected(filepath)
        self.save_backup()
        self.apply_task_filter()

        if errors:
            QMessageBox.warning(self.view, "撤销完成（部分失败）", "\n".join(errors[:10]))

    def play_task_video(self, filepath):
        video_path = self.get_organized_video_path(filepath)
        if video_path and os.path.exists(video_path):
            play_video(video_path, self.app_settings.get("custom_player_path", ""))
        else:
            QMessageBox.warning(self.view, "提示", "找不到对应的本地已归档视频文件。")

    def open_task_folder(self, filepath):
        video_path = self.get_organized_video_path(filepath)
        if video_path and os.path.exists(video_path):
            open_local_folder(video_path)
        else:
            # 尝试直接打开算出路径下的根文件夹
            info = self.task_files.get(filepath)
            if info and info.get("detail"):
                output_dir = self.view.path_input.text().strip()
                tmpl = self.view.tmpl_input.text().strip()
                target_folder = format_target_path(tmpl, output_dir, info["code"], info["detail"])
                if os.path.exists(target_folder):
                    open_local_folder(target_folder)
                    return
            QMessageBox.warning(self.view, "提示", "归档目录尚未创建。")

    def get_organized_video_path(self, filepath) -> Optional[str]:
        info = self.task_files.get(filepath)
        if not info or not info.get("detail"):
            return None
        output_dir = self.view.path_input.text().strip()
        tmpl = self.view.tmpl_input.text().strip()
        target_folder = format_target_path(tmpl, output_dir, info["code"], info["detail"])
        if not os.path.isdir(target_folder):
            return None
        
        # 寻找匹配的视频
        valid_extensions = VIDEO_EXTENSIONS
        try:
            for entry in os.listdir(target_folder):
                if entry.lower().endswith(valid_extensions) and info["code"].upper() in entry.upper():
                    return os.path.join(target_folder, entry)
        except Exception:
            pass
        return None

    def scrape_multiple_tasks(self, file_paths):
        output_dir = self.view.path_input.text().strip()
        if not output_dir:
            QMessageBox.warning(self.view, "警告", "请先选择目标保存路径！")
            return
            
        proxies = self.get_active_proxies()
        
        for fp in file_paths:
            info = self.task_files.get(fp)
            if not info or not info["code"] or TS.is_running(info["status"]):
                continue

            info["status"] = TS.SCRAPING
            self._set_status_cell(info["row"], TS.SCRAPING)
            self._refresh_preview_if_selected(fp)
            
            worker = ScrapeWorker(fp, info["code"], output_dir, "javdb", proxies, only_scrape=True)
            self.start_worker(worker)
        self.save_backup()
        self.apply_task_filter()

    def organize_multiple_tasks(self, file_paths):
        output_dir = self.view.path_input.text().strip()
        if not output_dir:
            QMessageBox.warning(self.view, "警告", "请先选择目标保存路径！")
            return
            
        todo_files = []
        for fp in file_paths:
            info = self.task_files.get(fp)
            if not info or not info["code"] or info["status"] == TS.ORGANIZING:
                continue
            todo_files.append(fp)
            
        if not todo_files:
            return

        # 1. 冲突预检并弹出抉择框
        conflict_resolution = self.pre_check_conflicts_and_prompt(todo_files, output_dir)
        if conflict_resolution is None:
            return  # 取消整理

        proxies = self.get_active_proxies()
        rename_tmpl = self.view.tmpl_input.text().strip()
        download_samples = self.view.chk_download_samples.isChecked()
        write_sub_tag = self.view.chk_subtitle_tag.isChecked()
        
        for fp in todo_files:
            info = self.task_files.get(fp)
            if not info:
                continue
            info["status"] = TS.ORGANIZING
            self._set_status_cell(info["row"], TS.ORGANIZING)
            self._refresh_preview_if_selected(fp)
            
            worker = ScrapeWorker(fp, info["code"], output_dir, "javdb", proxies, only_scrape=False, 
                                 cached_detail=info["detail"], extra_files=info.get("extra_files", []),
                                 rename_template=rename_tmpl, download_samples=download_samples,
                                 write_subtitle_tag=write_sub_tag, conflict_resolution=conflict_resolution)
            self.start_worker(worker)
        self.save_backup()
        self.apply_task_filter()

    def _scan_organized_index_with_progress(self, output_dir: str):
        """
        后台线程扫描归档目录建立 {番号: 路径} 索引，
        前台弹可取消的进度框保持 UI 响应。用户取消返回 None。
        """
        import threading
        import time
        from PySide6.QtWidgets import QApplication, QProgressDialog

        dlg = QProgressDialog("正在检查目标目录中的已归档影片...", "取消", 0, 0, self.view)
        dlg.setWindowTitle("防重预检")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(300)

        state = {"done": False, "cancelled": False, "scanned": 0, "total": 0}
        result = {}

        def on_progress(done, total):
            state["scanned"] = done
            state["total"] = total

        def work():
            try:
                result.update(build_organized_code_index(
                    output_dir,
                    cancel_check=lambda: state["cancelled"],
                    progress=on_progress,
                ))
            except Exception as e:
                log.error("防重预检扫描目录失败 (%s): %s", output_dir, e)
            finally:
                state["done"] = True

        threading.Thread(target=work, daemon=True).start()
        while not state["done"]:
            if dlg.wasCanceled():
                state["cancelled"] = True
                return None
            if state["total"]:
                dlg.setLabelText(
                    f"正在检查目标目录中的已归档影片... ({state['scanned']}/{state['total']})")
            QApplication.processEvents()
            time.sleep(0.03)
        dlg.close()
        return result

    def pre_check_conflicts_and_prompt(self, file_paths: list, output_dir: str) -> Optional[str]:
        """
        进行整理前的番号归档防重冲突校验。
        """
        has_virtual = any(fp.startswith("__virtual__:") for fp in file_paths)
        if has_virtual:
            reply = QMessageBox.question(
                self.view, "提示",
                "包含手动输入番号的虚拟影片，本地并无视频文件。是否继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply != QMessageBox.StandardButton.Yes:
                return None

        # 扫描重名目录：一次性后台建索引（NAS 上逐番号全扫会把 UI 冻死几分钟）
        check_files = [
            fp for fp in file_paths
            if (info := self.task_files.get(fp)) and info["code"] and info.get("detail")
        ]
        conflicts = []
        if check_files:
            index = self._scan_organized_index_with_progress(output_dir)
            if index is None:
                return None  # 用户取消扫描
            for fp in check_files:
                info = self.task_files[fp]
                existing = index.get(info["code"].upper())
                if existing:
                    conflicts.append((fp, info["code"], existing))

        if conflicts:
            dialog = ConflictResolutionDialog(conflicts, self.view)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                return dialog.selected_resolution()
            else:
                return None  # 取消执行整理
        
        return "keep_both"  # 无冲突时，默认保留两者机制

    def start_scraping(self):
        output_dir = self.view.path_input.text().strip()
        if not output_dir:
            QMessageBox.warning(self.view, "警告", "请先选择目标保存路径！")
            return

        # 确保默认输出目录按需创建
        if output_dir == str(config.OUTPUT_DIR['root']):
            config.ensure_output_dirs()

        todo_files = []
        done_files = []
        for fp, info in self.task_files.items():
            if not info["code"]:
                continue
            if TS.is_running(info["status"]):
                continue
            if info["status"] in (TS.SCRAPED, TS.ORGANIZED):
                done_files.append(fp)
            else:
                todo_files.append(fp)

        if not todo_files and not done_files:
            QMessageBox.information(self.view, "提示", "列表中没有可以刮削的影片")
            return

        if not todo_files and done_files:
            reply = QMessageBox.question(
                self.view, "重新刮削提示",
                "所选影片均已刮削，是否重新刮削？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.Yes:
                todo_files = done_files
                # 用户明确要求重新刮削：绕过磁盘缓存拿新数据
                rescrape_confirmed = True
            else:
                return
        else:
            rescrape_confirmed = False

        proxies = self.get_active_proxies()
        for fp in todo_files:
            info = self.task_files.get(fp)
            if not info:
                continue
            info["status"] = TS.SCRAPING
            self._set_status_cell(info["row"], TS.SCRAPING)
            self._refresh_preview_if_selected(fp)

            worker = ScrapeWorker(fp, info["code"], output_dir, "javdb", proxies, only_scrape=True,
                                 force_refresh=rescrape_confirmed)
            self.start_worker(worker)
        self.save_backup()
        self.apply_task_filter()

    def start_organizing(self):
        output_dir = self.view.path_input.text().strip()
        if not output_dir:
            QMessageBox.warning(self.view, "警告", "请先选择目标保存路径！")
            return

        # 确保默认输出目录按需创建
        if output_dir == str(config.OUTPUT_DIR['root']):
            config.ensure_output_dirs()

        todo_files = []
        done_files = []
        for fp, info in self.task_files.items():
            if not info["code"]:
                continue
            if info["status"] == TS.ORGANIZING:
                continue
            if TS.is_success(info["status"]):
                done_files.append(fp)
            else:
                todo_files.append(fp)

        if not todo_files and not done_files:
            QMessageBox.information(self.view, "提示", "列表中没有可以整理的视频")
            return

        if not todo_files and done_files:
            reply = QMessageBox.question(
                self.view, "重新整理提示",
                "所选影片均已整理成功，是否要重新整理？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.Yes:
                todo_files = done_files
            else:
                return

        # 冲突与虚拟任务预检
        resolution = self.pre_check_conflicts_and_prompt(todo_files, output_dir)
        if resolution is None:
            return  # 取消

        proxies = self.get_active_proxies()
        rename_tmpl = self.view.tmpl_input.text().strip()
        download_samples = self.view.chk_download_samples.isChecked()
        write_sub_tag = self.view.chk_subtitle_tag.isChecked()

        for fp in todo_files:
            info = self.task_files.get(fp)
            if not info:
                continue
            info["status"] = TS.ORGANIZING
            self._set_status_cell(info["row"], TS.ORGANIZING)
            self._refresh_preview_if_selected(fp)

            worker = ScrapeWorker(fp, info["code"], output_dir, "javdb", proxies, only_scrape=False, 
                                 cached_detail=info["detail"], extra_files=info.get("extra_files", []),
                                 rename_template=rename_tmpl, download_samples=download_samples,
                                 write_subtitle_tag=write_sub_tag, conflict_resolution=resolution)
            self.start_worker(worker)
        self.save_backup()
        self.apply_task_filter()

    # ================== 后台线程信号槽 ==================
    def on_worker_destroyed(self, worker):
        self.active_workers.discard(worker)
        fp = getattr(worker, 'file_path', None)
        if fp and self.running_scrape_workers.get(fp) == worker:
            self.running_scrape_workers.pop(fp, None)

    def on_worker_started(self, filepath):
        if filepath not in self.task_files:
            return
        info = self.task_files[filepath]
        row = info.get("row", -1)
        if row < 0 or row >= self.view.table.rowCount():
            return
        info["status"] = TS.STARTED
        try:
            self.view.table.removeCellWidget(row, 3)
            self._set_status_cell(row, TS.STARTED)
            self._refresh_preview_if_selected(filepath)
            self.save_backup()
            self.apply_task_filter()
        except Exception as e:
            log.error(f"Error on_worker_started: {e}")

    def on_worker_progress(self, filepath, message):
        if filepath not in self.task_files:
            return
        info = self.task_files[filepath]
        # 进度文案只进 progress_text，绝不覆盖 status——
        # 覆盖会让状态集合变成开放的自由文本，破坏过滤与恢复逻辑
        info["progress_text"] = message
        row = info.get("row", -1)
        if row < 0 or row >= self.view.table.rowCount():
            return
            
        import re
        match = re.search(r"\((\d+)/(\d+)\)", message)
        try:
            if match:
                current = int(match.group(1))
                total = int(match.group(2))
                
                widget = self.view.table.cellWidget(row, 3)
                if not widget:
                    self._set_status_cell(row, "")
                    widget = QWidget()
                    layout = QVBoxLayout(widget)
                    layout.setContentsMargins(5, 2, 5, 2)
                    layout.setSpacing(2)
                    
                    lbl = QLabel(message)
                    lbl.setStyleSheet("color: #1A1C2E; font-size: 11px; font-weight: normal; background-color: transparent;")
                    lbl.setObjectName("ProgressLabel")
                    
                    bar = QProgressBar()
                    bar.setObjectName("ProgressBar")
                    bar.setRange(0, total)
                    bar.setValue(current)
                    bar.setTextVisible(False)
                    bar.setStyleSheet("""
                        QProgressBar {
                            border: 1px solid #E5EAF2;
                            border-radius: 3px;
                            background-color: #F0F2F5;
                            height: 6px;
                        }
                        QProgressBar::chunk {
                            background-color: #FF5924;
                            border-radius: 2px;
                        }
                    """)
                    
                    layout.addWidget(lbl)
                    layout.addWidget(bar)
                    widget.setLayout(layout)
                    self.view.table.setCellWidget(row, 3, widget)
                else:
                    lbl = widget.findChild(QLabel, "ProgressLabel")
                    bar = widget.findChild(QProgressBar, "ProgressBar")
                    if lbl:
                        lbl.setText(message)
                    if bar:
                        bar.setRange(0, total)
                        bar.setValue(current)
            else:
                self.view.table.removeCellWidget(row, 3)
                self._set_status_cell(row, message)
                self._refresh_preview_if_selected(filepath)
        except Exception as e:
            log.error(f"Error on_worker_progress: {e}")

    def on_worker_preview_loaded(self, filepath, detail):
        if filepath not in self.task_files:
            return
        self.task_files[filepath]["detail"] = detail
        
        self.save_backup()
        try:
            self._refresh_preview_if_selected(filepath)
        except Exception as e:
            log.error(f"Error show_preview_details in preview_loaded: {e}")

    def on_worker_finished(self, filepath, status):
        if filepath not in self.task_files:
            return
        info = self.task_files[filepath]
        row = info.get("row", -1)
        if 0 <= row < self.view.table.rowCount():
            try:
                self.view.table.removeCellWidget(row, 3)
                info.pop("progress_text", None)
                if status == "success":
                    info["status"] = TS.ORGANIZED
                    self._set_status_cell(row, TS.display_text(TS.ORGANIZED))
                    
                    if not filepath.startswith("__virtual__:"):
                        parent_dir = os.path.dirname(filepath)
                        self.processed_parent_dirs.add(parent_dir)
                        # 联动分段文件目录
                        for extra_f in info.get("extra_files", []):
                            self.processed_parent_dirs.add(os.path.dirname(extra_f))
                elif status == "scrape_success":
                    info["status"] = TS.SCRAPED
                    self._set_status_cell(row, TS.SCRAPED)
                elif status == "cancelled":
                    info["status"] = TS.CANCELLED
                    self._set_status_cell(row, TS.CANCELLED)
                else:
                    info["status"] = TS.failed(status)
                    self._set_status_cell(row, TS.display_text(info["status"]))

                self._refresh_preview_if_selected(filepath)
                self.save_backup()
                self.apply_task_filter()
            except Exception as e:
                log.error(f"Error updating UI in on_worker_finished: {e}")

        # 检查是否所有正在执行的任务都已执行完毕
        all_done = True
        for fp, t_info in self.task_files.items():
            if TS.is_running(t_info.get("status", "")):
                all_done = False
                break

        if all_done and self.processed_parent_dirs:
            # 延迟到事件循环下一拍再弹框：on_worker_finished 内直接 exec 模态框
            # 会开局部事件循环，期间其他 worker 的 finished 信号导致本函数重入、双弹框
            QTimer.singleShot(0, self._prompt_cleanup_empty_dirs)

    def _prompt_cleanup_empty_dirs(self):
        if self._cleanup_prompt_showing or not self.processed_parent_dirs:
            return
        self._cleanup_prompt_showing = True
        try:
            empty_dirs = clean_empty_parent_dirs(self.processed_parent_dirs)
            if empty_dirs:
                dir_list_str = "\n".join(empty_dirs)
                reply = QMessageBox.question(
                    self.view,
                    "清理空文件夹",
                    f"以下原视频所在的文件夹在整理后已变为空，是否删除它们？\n\n{dir_list_str}",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No
                )
                if reply == QMessageBox.StandardButton.Yes:
                    # 只删真空目录（rmdir），确认期间新写入的文件会让删除自然失败
                    for pdir in empty_dirs:
                        remove_empty_dir(pdir)
            self.processed_parent_dirs.clear()
            self.save_backup()
        finally:
            self._cleanup_prompt_showing = False

    def handle_selection_changed(self):
        selected_ranges = self.view.table.selectedRanges()
        if not selected_ranges:
            self.reset_preview_panel()
            return
            
        row = self.view.table.currentRow()
        if row < 0:
            row = selected_ranges[0].topRow()
        filepath = self._fp_by_row(row)
        info = self.task_files.get(filepath) if filepath else None

        if not filepath or not info:
            self.reset_preview_panel()
            return

        self._render_task_preview(filepath, info)

    def show_preview_details(self, detail: dict, filepath: str, loaded_local: bool = False):
        self.current_preview_filepath = filepath
        code = detail.get("code", "")
        title = detail.get("title", "")
        self.view.lbl_info_title.setText(build_detail_title_html(code, title))

        actors_str = ", ".join(detail.get("actors", [])) or "无"
        studio_str = detail.get("maker", "") or detail.get("publisher", "") or detail.get("producer", "") or detail.get("series", "") or "无"
        date_str = detail.get("date", "") or "无"
        
        info_details_text = (
            f"片商: {studio_str}\n"
            f"发行日期: {date_str}\n"
            f"演员: {actors_str}\n\n"
        )
        if not filepath.startswith("__virtual__:"):
            if loaded_local:
                output_dir = self.view.path_input.text().strip()
                tmpl = self.view.tmpl_input.text().strip()
                target_folder = format_target_path(tmpl, output_dir, code, detail)
                info_details_text += f"整理后路径: {self._wrap_break(target_folder)}\n\n"
            else:
                info_details_text += f"原文件路径: {self._wrap_break(filepath)}\n\n"
                # 显示附加的分段信息
                extra_files = self.task_files[filepath].get("extra_files", [])
                if extra_files:
                    info_details_text += f"包含其他分段 ({len(extra_files)}个):\n"
                    for ext_f in extra_files:
                        info_details_text += f"  - {self._wrap_break(os.path.basename(ext_f))}\n"
                    info_details_text += "\n"
            
        info_details_text += f"标签: {', '.join(detail.get('tags', []))}"
        self.view.lbl_info_details.setText(info_details_text)

        # 渲染磁力表格
        self.view.table_magnet.setSortingEnabled(False)
        self.view.table_magnet.setRowCount(0)
        
        magnets = detail.get("magnets", [])
        self.view.lbl_magnet_title.setText(
            "磁力链接获取失败: " + detail['magnet_error'] if detail.get('magnet_error') else
            ("磁力链接 (点击复制):" if magnets else "磁力链接: 暂无资源"))
        import re
        for mag in magnets:
            if isinstance(mag, str):
                mag = {"magnet": mag, "size_text": "未知大小"}
            elif not isinstance(mag, dict):
                continue
            row = self.view.table_magnet.rowCount()
            self.view.table_magnet.insertRow(row)

            magnet_link = mag.get("magnet") or mag.get("link") or ""

            if "magnet" in mag:
                size_text = mag.get("size_text") or "未知大小"
                date_match = re.search(r'\d{4}-\d{2}-\d{2}', size_text)
                if date_match:
                    d_str = date_match.group(0)
                    size_str = size_text.replace(d_str, "").strip(", ")
                else:
                    d_str = "-"
                    size_str = size_text
                size_mb = mag.get("size_mb") or self._parse_size_mb(size_str)
            else:
                size_str = mag.get("size") or "未知大小"
                d_str = mag.get("share_date") or "-"
                size_mb = self._parse_size_mb(size_str)

            size_item = SortableTableWidgetItem(size_str, size_mb)
            size_item.setFlags(size_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            size_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.view.table_magnet.setItem(row, 0, size_item)

            date_item = SortableTableWidgetItem(d_str, d_str)
            date_item.setFlags(date_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            date_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.view.table_magnet.setItem(row, 1, date_item)

            # 用 QWidget 容器包裹按钮，在 macOS 下避免原生按钮强制白化遮罩并行内限制大小
            container = QWidget()
            layout = QHBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
            layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

            btn_copy = QPushButton("复制")
            btn_copy.setObjectName("CopyMagnetBtn")
            btn_copy.setStyleSheet("""
                QPushButton {
                    background-color: #FF5924;
                    color: #FFFFFF;
                    border: 1px solid #FF5924;
                    border-radius: 6px;
                    padding: 3px 8px;
                    font-size: 11px;
                    font-weight: bold;
                    min-width: 44px;
                }
                QPushButton:hover {
                    background-color: #FF8550;
                    border-color: #FF8550;
                }
                QPushButton:pressed {
                    background-color: #E04414;
                    border-color: #E04414;
                }
            """)
            btn_copy.clicked.connect(lambda checked=False, link=magnet_link: self.copy_to_clipboard(link))
            layout.addWidget(btn_copy)
            self.view.table_magnet.setCellWidget(row, 2, container)

        self.view.table_magnet.sortByColumn(0, Qt.SortOrder.DescendingOrder)
        self.view.table_magnet.setSortingEnabled(True)

        # 渲染海报图片
        poster_loaded = False
        w, h = self.view.lbl_cover.width(), self.view.lbl_cover.height()

        if loaded_local:
            output_dir = self.view.path_input.text().strip()
            tmpl = self.view.tmpl_input.text().strip()
            local_poster_path = os.path.join(format_target_path(tmpl, output_dir, code, detail), "poster.jpg")
            
            cache_key = (local_poster_path, w, h)
            if cache_key in self.pixmap_cache:
                self.view.lbl_cover.setPixmap(self.pixmap_cache[cache_key])
                poster_loaded = True
            elif os.path.exists(local_poster_path):
                pixmap = QPixmap(local_poster_path)
                if not pixmap.isNull():
                    scaled_pixmap = pixmap.scaled(w, h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                    self._cache_pixmap(cache_key, scaled_pixmap)
                    self.view.lbl_cover.setPixmap(scaled_pixmap)
                    poster_loaded = True

        if not poster_loaded:
            cover_url = detail.get("cover_url")
            if cover_url:
                cache_key = (cover_url, w, h)
                if cache_key in self.pixmap_cache:
                    self.view.lbl_cover.setPixmap(self.pixmap_cache[cache_key])
                    poster_loaded = True
                else:
                    self.view.lbl_cover.setText("正在加载海报...")
                    self._start_image_worker(filepath, cover_url, is_poster=True)
                    poster_loaded = True
            
            if not poster_loaded:
                self.view.lbl_cover.setText("暂无封面")

        # 清空剧照 samples_layout
        if hasattr(self.view, "samples_layout"):
            while self.view.samples_layout.count():
                item = self.view.samples_layout.takeAt(0)
                widget = item.widget()
                if widget:
                    widget.deleteLater()

        # 渲染剧照样品预览
        if loaded_local:
            output_dir = self.view.path_input.text().strip()
            tmpl = self.view.tmpl_input.text().strip()
            local_folder = format_target_path(tmpl, output_dir, code, detail)
            local_extrafanart_dir = os.path.join(local_folder, "extrafanart")
            
            if os.path.exists(local_extrafanart_dir):
                for file_name in sorted(os.listdir(local_extrafanart_dir)):
                    if file_name.lower().endswith(('.jpg', '.jpeg', '.png')):
                        full_img_path = os.path.join(local_extrafanart_dir, file_name)
                        
                        cache_key = (full_img_path, 90)
                        lbl = ClickableLabel()
                        lbl.setCursor(Qt.CursorShape.PointingHandCursor)
                        
                        if cache_key in self.pixmap_cache:
                            lbl.setPixmap(self.pixmap_cache[cache_key])
                            lbl.pixmap_data = QPixmap(full_img_path)
                        else:
                            pix = QPixmap(full_img_path)
                            if not pix.isNull():
                                scaled_pix = pix.scaledToHeight(90, Qt.TransformationMode.SmoothTransformation)
                                self._cache_pixmap(cache_key, scaled_pix)
                                lbl.setPixmap(scaled_pix)
                                lbl.pixmap_data = pix
                        
                        lbl.clicked.connect(self.show_zoomed_image)
                        self.view.samples_layout.addWidget(lbl)
        else:
            thumbnails = detail.get("thumbnail_images", [])
            if thumbnails:
                urls_to_load = thumbnails[1:] if len(thumbnails) > 1 else thumbnails
                for url in urls_to_load:
                    cache_key = (url, 90)
                    if cache_key in self.pixmap_cache:
                        lbl = ClickableLabel()
                        lbl.setCursor(Qt.CursorShape.PointingHandCursor)
                        lbl.setPixmap(self.pixmap_cache[cache_key])
                        
                        raw_key = (url, "raw")
                        if raw_key in self.raw_pixmap_cache:
                            lbl.pixmap_data = self.raw_pixmap_cache[raw_key]
                        else:
                            lbl.pixmap_data = self.pixmap_cache[cache_key]
                            
                        lbl.clicked.connect(self.show_zoomed_image)
                        self.view.samples_layout.addWidget(lbl)
                    else:
                        self._start_image_worker(filepath, url, is_poster=False)

    def on_network_image_completed(self, filepath, url):
        # 无论成功、HTTP 错误还是超时，都解除去重锁，允许切回/重试。
        self._pending_image_urls.discard((filepath, url))

    def on_network_image_failed(self, filepath, url, message, is_poster):
        log.warning("图片加载失败 %s: %s", url, message)
        if self.current_preview_filepath == filepath and is_poster:
            detail = self.task_files.get(filepath, {}).get("detail") or {}
            if detail.get("cover_url") == url:
                self.view.lbl_cover.setText(f"海报加载失败: {message}")

    def on_network_image_loaded(self, filepath, url, data, is_poster):
        self._pending_image_urls.discard((filepath, url))
        if self.current_preview_filepath == filepath:
            pix = QPixmap()
            pix.loadFromData(data)
            if pix.isNull():
                self.on_network_image_failed(filepath, url, "图片解码失败", is_poster)
                return
            if is_poster:
                w, h = self.view.lbl_cover.width(), self.view.lbl_cover.height()
                scaled_pix = pix.scaled(w, h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                self._cache_pixmap((url, w, h), scaled_pix)
                self.view.lbl_cover.setPixmap(scaled_pix)
            else:
                h_target = 90
                cache_key = (url, h_target)
                raw_key = (url, "raw")

                # 缓存里已有说明该 URL 的剧照标签已渲染过（并发 worker / 切回视图），避免重复添加
                if cache_key in self.pixmap_cache:
                    return

                self._cache_raw_pixmap(raw_key, pix)
                scaled_pix = pix.scaledToHeight(h_target, Qt.TransformationMode.SmoothTransformation)
                self._cache_pixmap(cache_key, scaled_pix)

                lbl = ClickableLabel()
                lbl.setCursor(Qt.CursorShape.PointingHandCursor)
                lbl.setPixmap(scaled_pix)
                lbl.pixmap_data = pix
                lbl.clicked.connect(self.show_zoomed_image)
                self.view.samples_layout.addWidget(lbl)

    def show_zoomed_image(self, clicked_label):
        pixmaps = []
        current_index = 0
        if hasattr(self.view, "samples_layout"):
            for i in range(self.view.samples_layout.count()):
                widget = self.view.samples_layout.itemAt(i).widget()
                if isinstance(widget, ClickableLabel) and widget.pixmap_data:
                    pixmaps.append(widget.pixmap_data)
                    if widget == clicked_label:
                        current_index = len(pixmaps) - 1

        if pixmaps:
            dialog = PhotoDialog(pixmaps, current_index, self.view)
            dialog.exec()

    def reset_preview_panel(self):
        self.current_preview_filepath = None
        self.view.lbl_cover.setText("选择影片以预览海报")
        self.view.lbl_cover.setPixmap(QPixmap())
        self.view.lbl_info_title.setText(
            "<div style='margin-top: 10px; color: #8E8E93; font-size: 13px; font-weight: bold;'>影片番号与标题</div>"
        )
        self.view.lbl_info_details.setText("制片商: -\n发行日期: -\n演员: -")
        self.view.table_magnet.setRowCount(0)
        self.view.lbl_magnet_title.setText("磁力链接 (点击复制):")
        
        if hasattr(self.view, "samples_layout"):
            while self.view.samples_layout.count():
                item = self.view.samples_layout.takeAt(0)
                widget = item.widget()
                if widget:
                    widget.deleteLater()

    def _parse_size_mb(self, size_str) -> float:
        return parse_size_mb(size_str)

    def test_proxy_connection(self):
        proxy = self.view.proxy_input.text().strip()
        self.view.lbl_proxy_status.setText("正在测试 JAVDB 连通性...")
        self.view.lbl_proxy_status.setStyleSheet("color: #E5C158;")
        self.view.btn_test_proxy.setEnabled(False)

        worker = ProxyTestWorker(proxy)
        worker.setAutoDelete(False)
        self.active_workers.add(worker)

        def on_test_finished(success, msg):
            self.view.lbl_proxy_status.setText(msg)
            if success:
                self.view.lbl_proxy_status.setStyleSheet("color: #34C759;")
            else:
                self.view.lbl_proxy_status.setStyleSheet("color: #FF453A;")
            self.view.btn_test_proxy.setEnabled(self.view.chk_custom_proxy.isChecked())

        worker.signals.finished.connect(on_test_finished)
        worker.signals.finished_worker.connect(self.on_worker_destroyed)
        self.thread_pool.start(worker)

    @staticmethod
    def _parse_cookie_input_to_dict(cookie_str: str) -> dict:
        return parse_cookie_input_to_dict(cookie_str)

    def load_cookie_config(self):
        cookie_path = config.COOKIE_FILE
        if os.path.exists(cookie_path):
            try:
                with open(cookie_path, 'r', encoding='utf-8') as f:
                    cookies_data = json.load(f)
                    if isinstance(cookies_data, dict):
                        cookie_str = "; ".join([f"{k}={v}" for k, v in cookies_data.items()])
                        self.view.cookie_input.setText(cookie_str)
            except Exception as e:
                log.warning("加载本地 Cookie 配置失败: %s", e)

    def save_cookie_config(self):
        cookie_str = self.view.cookie_input.text().strip()
        if not cookie_str:
            QMessageBox.information(self.view, "提示", "Cookie 为空")
            return
            
        cookies_dict = self._parse_cookie_input_to_dict(cookie_str)

        cookie_path = config.COOKIE_FILE
        try:
            with open(cookie_path, 'w', encoding='utf-8') as f:
                json.dump(cookies_dict, f, indent=2)
            QMessageBox.information(self.view, "成功", "Cookie 已成功保存至本地 cookies.json")
        except Exception as e:
            QMessageBox.critical(self.view, "错误", f"Cookie 保存失败: {e}")

    def auto_save_cookie_config(self):
        """防抖自动保存 Cookie，避免每次按键同步写盘"""
        self._save_cookie_timer.start()

    def _do_auto_save_cookie_config(self):
        cookie_str = self.view.cookie_input.text().strip()
        cookies_dict = self._parse_cookie_input_to_dict(cookie_str)
        
        cookie_path = config.COOKIE_FILE
        try:
            with open(cookie_path, 'w', encoding='utf-8') as f:
                json.dump(cookies_dict, f, indent=2)
        except Exception as e:
            log.error(f"自动保存 Cookie 失败: {e}")

    def retry_failed_tasks(self):
        # 按失败阶段分别重试：有 detail 说明刮削已成功、失败发生在整理阶段。
        # 只重试失败项本身，不把列表里其他等待中的任务一并带上。
        scrape_fps = []
        organize_fps = []
        for fp, info in self.task_files.items():
            status = info.get("status", "")
            if TS.is_failed(status):
                info["status"] = TS.WAITING
                row = info["row"]
                self._set_status_cell(row, TS.WAITING)
                self._refresh_preview_if_selected(fp)
                (organize_fps if info.get("detail") else scrape_fps).append(fp)

        if not scrape_fps and not organize_fps:
            QMessageBox.information(self.view, "提示", "列表中没有失败的任务需要重试")
            return

        self.save_backup()
        if scrape_fps:
            self.scrape_multiple_tasks(scrape_fps)
        if organize_fps:
            self.organize_multiple_tasks(organize_fps)
        self.apply_task_filter()

    def copy_to_clipboard(self, text):
        if text:
            clipboard = QGuiApplication.clipboard()
            clipboard.setText(text)
            QMessageBox.information(self.view, "提示", "磁力链接已成功复制到剪贴板！")
