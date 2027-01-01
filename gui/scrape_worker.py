import json
import os
import re
import shutil
import threading
import traceback
import requests
from PySide6.QtCore import QRunnable, QObject, Signal
from lib.adapter_factory import AdapterFactory
from lib import detail_cache
from lib import undo_journal
from helpers.subtitle_helper import find_matching_subtitles, move_and_rename_subtitles
from helpers.template_helper import format_target_path, clean_path_component
from lib.logger import get_logger

log = get_logger(__name__)

# 线程本地适配器缓存：QThreadPool 的每个工作线程复用自己的实例
# （连接与 TLS 会话得以保持），线程之间互不共享（并发安全）。
# 切勿改回 AdapterFactory 的类级单例——多 worker 并发时会互相清除实例。
_thread_local = threading.local()


def _cookie_file_mtime() -> float:
    try:
        import config
        return os.path.getmtime(config.COOKIE_FILE)
    except OSError:
        return 0.0


def _get_thread_adapter(platform_name: str, proxies: dict = None):
    cookie_ver = _cookie_file_mtime() if platform_name == 'javdb' else 0.0
    key = f"{platform_name}:{json.dumps(proxies, sort_keys=True, default=str)}:{cookie_ver}"
    cache = getattr(_thread_local, 'adapters', None)
    if cache is None:
        cache = _thread_local.adapters = {}
    if key not in cache:
        # 清理同平台旧缓存实例（例如切换代理或更新 Cookie 后），关闭旧 Session 防止 FD 泄漏
        prefix = f"{platform_name}:"
        for old_key in [k for k in cache if k.startswith(prefix)]:
            old_adapter = cache.pop(old_key, None)
            for attr in ('session', 'http'):
                sess = getattr(old_adapter, attr, None) or getattr(getattr(old_adapter, 'api', None), attr, None)
                if sess and hasattr(sess, 'close'):
                    try:
                        sess.close()
                    except Exception:
                        pass
        cache[key] = AdapterFactory.create_adapter(platform_name, proxies=proxies)
    return cache[key]

class WorkerSignals(QObject):
    started = Signal(str)           # filepath
    preview_loaded = Signal(str, dict)  # filepath, video_detail
    finished = Signal(str, str)     # filepath, status ("success" or error message)
    progress = Signal(str, str)     # filepath, current action description
    finished_worker = Signal(object) # worker object itself

class ScrapeWorker(QRunnable):
    def __init__(self, file_path: str, code: str, output_dir: str, platform: str, proxies: dict = None, 
                 only_scrape: bool = False, cached_detail: dict = None, extra_files: list = None,
                 rename_template: str = "{actor}/{[code]} {title}", download_samples: bool = True,
                 write_subtitle_tag: bool = True, conflict_resolution: str = "keep_both",
                 force_refresh: bool = False):
        super().__init__()
        self.file_path = file_path
        self.code = code
        self.output_dir = output_dir
        self.platform = platform
        self.proxies = proxies
        self.only_scrape = only_scrape
        self.cached_detail = cached_detail
        self.extra_files = extra_files if extra_files is not None else []
        self.rename_template = rename_template
        self.download_samples = download_samples
        self.write_subtitle_tag = write_subtitle_tag
        self.conflict_resolution = conflict_resolution
        self.force_refresh = force_refresh
        self.signals = WorkerSignals()
        self.is_cancelled = False

    def _download_image_bytes(self, img_url: str, timeout: int = 10):
        """使用浏览器指纹 + 自动 Referer + Content-Type 校验下载图片字节，防止 403 或落盘损坏 HTML。"""
        from urllib.parse import urlsplit
        parts = urlsplit(img_url)
        referer = f"{parts.scheme}://{parts.netloc}/" if parts.scheme and parts.netloc else ""
        headers = {
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        }
        if referer:
            headers["Referer"] = referer
        sess = None
        try:
            try:
                from curl_cffi import requests as browser_requests
                sess = browser_requests.Session(impersonate="chrome120")
                r = sess.get(img_url, timeout=timeout, proxies=self.proxies, headers=headers)
            except ImportError:
                r = requests.get(img_url, timeout=timeout, proxies=self.proxies, headers=headers)
            if r.status_code != 200 or not r.content:
                return None
            content_type = r.headers.get("Content-Type", "").lower()
            if "text/html" in content_type:
                log.warning("下载图片返回 HTML 非图片内容，已忽略: %s", img_url)
                return None
            return r.content
        finally:
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass

    def _copy_file_cancellable(self, src: str, dst: str, chunk_size: int = 16 * 1024 * 1024):
        """
        分块复制，块间检查取消标记。
        被取消时删除写了一半的目标文件后返回（不删源文件）。
        """
        total = os.path.getsize(src)
        copied = 0
        try:
            with open(src, 'rb') as fsrc, open(dst, 'wb') as fdst:
                while True:
                    if self.is_cancelled:
                        break
                    chunk = fsrc.read(chunk_size)
                    if not chunk:
                        break
                    fdst.write(chunk)
                    copied += len(chunk)
                    if total > 0:
                        self.signals.progress.emit(
                            self.file_path, f"正在跨盘复制影片... {copied * 100 // total}%")
        except Exception:
            try:
                os.remove(dst)
            except OSError:
                pass
            raise
        if self.is_cancelled:
            try:
                os.remove(dst)
            except OSError:
                pass

    def run(self):
        self.signals.started.emit(self.file_path)
        try:
            try:
                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return

                if not self.code:
                    self.signals.finished.emit(self.file_path, "未识别出番号，请双击补充。")
                    return

                if ".." in self.code or "/" in self.code or "\\" in self.code:
                    raise PermissionError(f"安全校验失败：检测到恶意番号或路径穿越符号 ({self.code})")

                errors = []
                detail = dict(self.cached_detail) if self.cached_detail else None
                if detail:
                    self.signals.progress.emit(self.file_path, "使用已缓存的刮削数据...")
                elif not self.force_refresh:
                    detail = detail_cache.get("javdb", self.code)
                    if detail:
                        self.signals.progress.emit(self.file_path, "命中本地刮削缓存...")

                if detail and detail.get('source') == 'javbus' and not detail.get('magnets_loaded'):
                    detail = None

                if not detail:
                    for source in ('javdb', 'javbus', 'jav321'):
                        if self.is_cancelled:
                            self.signals.finished.emit(self.file_path, "cancelled")
                            return
                        self.signals.progress.emit(
                            self.file_path, f"正在从 {source.upper()} 平台刮削数据...")
                        try:
                            adapter = _get_thread_adapter(source, self.proxies)
                            detail = adapter.get_video_by_code(self.code)
                            if detail:
                                detail['source'] = source
                                # 保留既有缓存命名空间，内容记录实际来源。
                                detail_cache.put("javdb", self.code, detail)
                                break
                        except Exception as error:
                            errors.append(f"{source.upper()}: {error}")
                            log.error("[%s] 刮削失败: %s", source.upper(), error)

                if not detail:
                    message = ("刮削失败: " + "；".join(errors) if errors else
                               f"在平台中找不到番号: {self.code}")
                    self.signals.finished.emit(self.file_path, message)
                    return

                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return

                self.signals.preview_loaded.emit(self.file_path, detail)

                if self.only_scrape:
                    self.signals.finished.emit(self.file_path, "scrape_success")
                    return

                # 2. 根据模板计算目标文件夹绝对路径
                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return
                self.signals.progress.emit(self.file_path, "正在生成归档路径...")
                target_folder = format_target_path(self.rename_template, self.output_dir, self.code, detail)
                
                # 安全防御（realpath 防符号链接逃逸，commonpath 防前缀绕过，捕获跨盘 ValueError）
                abs_target = os.path.realpath(target_folder)
                abs_output = os.path.realpath(self.output_dir)
                try:
                    in_output = os.path.commonpath([abs_target, abs_output]) == abs_output
                except ValueError:
                    in_output = False
                if not in_output:
                    raise PermissionError(f"安全校验失败：目标路径试图跳出根保存目录 ({abs_target})")
                    
                try:
                    os.makedirs(target_folder, exist_ok=True)
                except PermissionError:
                    raise OSError(13, f"创建目标文件夹失败：无权限访问或写入目标路径 '{target_folder}'。请检查路径是否存在或已授予完全磁盘访问权限。")

                safe_code = clean_path_component(self.code) or "UNKNOWN"

                # 3. 处理字幕和重命名整理
                has_subtitle_file = False
                journal_moves = []  # [(原路径, 新路径)]，供撤销整理回放
                video_files = []
                if not self.file_path.startswith("__virtual__:"):
                    video_files = [self.file_path] + self.extra_files
                    # 过滤掉物理不存在的文件
                    video_files = [f for f in video_files if os.path.exists(f)]
                    video_files.sort() # 保证 -cd1, -cd2 顺序稳定

                if video_files:
                    if self.is_cancelled:
                        self.signals.finished.emit(self.file_path, "cancelled")
                        return
                    self.signals.progress.emit(self.file_path, "正在移动与重命名影片及外挂字幕...")
                    
                    for idx, v_path in enumerate(video_files):
                        if self.is_cancelled:
                            self.signals.finished.emit(self.file_path, "cancelled")
                            return
                        ext = os.path.splitext(v_path)[1]
                        
                        # 查找外挂字幕
                        subs = find_matching_subtitles(v_path)
                        if subs:
                            has_subtitle_file = True
                            
                        # 智能多 CD 命名规则
                        cd_suffix = ""
                        # 只匹配文件名"末尾"的分段标记，避免 file_backup.mp4 里的 _b 误判
                        base_no_ext = os.path.splitext(os.path.basename(v_path))[0].lower()
                        cd_match = re.search(r'[-_](cd\d+|[ab])$', base_no_ext)
                        if cd_match:
                            cd_suffix = f"-{cd_match.group(1).upper()}"
                        # 如果没有分段标记但确实有多个视频，按索引分段
                        if not cd_suffix and len(video_files) > 1:
                            cd_suffix = f"-CD{idx+1}"
                            
                        target_video_name = f"{safe_code}{cd_suffix}{ext}"
                        target_video_path = os.path.join(target_folder, target_video_name)
                        
                        # 冲突检验与解决
                        if os.path.exists(target_video_path):
                            if self.conflict_resolution == "skip":
                                continue
                            elif self.conflict_resolution == "only_meta":
                                pass # 不移动视频，继续往下做元数据写入
                            elif self.conflict_resolution == "keep_both":
                                # 附带副本后缀，探测到不存在的名字为止，避免覆盖旧副本
                                copy_idx = 1
                                while True:
                                    copy_tag = "_副本" if copy_idx == 1 else f"_副本{copy_idx}"
                                    target_video_name = f"{safe_code}{cd_suffix}{copy_tag}{ext}"
                                    target_video_path = os.path.join(target_folder, target_video_name)
                                    if not os.path.exists(target_video_path):
                                        break
                                    copy_idx += 1
                            elif self.conflict_resolution == "overwrite":
                                try:
                                    os.remove(target_video_path)
                                except Exception:
                                    pass

                        # 执行物理移动或拷贝
                        if self.conflict_resolution != "only_meta" and os.path.abspath(v_path) != os.path.abspath(target_video_path):
                            try:
                                os.rename(v_path, target_video_path)
                            except Exception:
                                try:
                                    # 跨盘降级为分块复制：几十 GB 的文件期间可响应取消
                                    self._copy_file_cancellable(v_path, target_video_path)
                                    if self.is_cancelled:
                                        self.signals.finished.emit(self.file_path, "cancelled")
                                        return
                                    os.remove(v_path)
                                except Exception as move_err:
                                    raise OSError(move_err.errno if hasattr(move_err, 'errno') else 1, f"移动视频失败: {move_err}")
                            journal_moves.append((v_path, target_video_path))

                        # 同步移动外挂字幕
                        if subs:
                            journal_moves.extend(
                                move_and_rename_subtitles(v_path, target_video_path, subs))

                # 4. 写入元数据 NFO
                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return
                self.signals.progress.emit(self.file_path, "正在生成元数据 NFO...")
                nfo_path = os.path.join(target_folder, f"{safe_code}.nfo")
                
                abs_nfo = os.path.realpath(nfo_path)
                try:
                    nfo_in_output = os.path.commonpath([abs_nfo, abs_output]) == abs_output
                except ValueError:
                    nfo_in_output = False
                if not nfo_in_output:
                    raise PermissionError(f"安全校验失败：NFO 写路径试图跳出根保存目录 ({abs_nfo})")
                if os.path.commonpath([abs_nfo, abs_output]) != abs_output:
                    raise PermissionError(f"安全校验失败：NFO 写路径试图跳出根保存目录 ({abs_nfo})")
                
                # 是否判定为中文字幕。
                # 注意不能用 self.code.endswith("C")：code_extractor 在提取时
                # 已剥掉 -C/-CH 后缀，只能回看原始文件名。
                orig_name = os.path.basename(self.file_path)
                has_c_suffix = bool(
                    re.search(r'(?i)[-_](ch|c)\b', orig_name)
                    or re.search(r'(?<=\d)[cC]\b', orig_name)
                    or "中文" in orig_name or "字幕" in orig_name
                )
                is_chinese_sub = False
                if has_c_suffix or "中文字幕" in detail.get("tags", []) or has_subtitle_file:
                    is_chinese_sub = True
                    
                tags = list(detail.get("tags", []))
                if is_chinese_sub and self.write_subtitle_tag and "中文字幕" not in tags:
                    tags.append("中文字幕")
                
                # studio 只放片商（series 是合集概念，写 <set>，混进 studio 会
                # 污染媒体库的片商筛选）
                # javdb 评分是 5 分制文本（如 "4.48分, 由652人評價"），换算 10 分制
                rating_10 = ""
                rating_match = re.search(r'(\d+(?:\.\d+)?)', str(detail.get("rating", "")))
                if rating_match:
                    rating_10 = f"{float(rating_match.group(1)) * 2:.1f}"

                nfo_data = {
                    "code": self.code,
                    "title": detail.get("title", ""),
                    "date": detail.get("date", ""),
                    "studio": detail.get("maker", "") or detail.get("publisher", "") or detail.get("producer", ""),
                    "series": detail.get("series", ""),
                    "tags": tags,
                    "actors": detail.get("actors", []),
                    "plot": detail.get("plot", ""),
                    "rating": rating_10,
                    "trailer": detail.get("preview_video", ""),
                    "javdb_id": detail.get("video_id", ""),
                }
                from lib.nfo_generator import generate_nfo
                generate_nfo(nfo_data, nfo_path)

                # 5. 下载海报大图 poster.jpg
                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return
                self.signals.progress.emit(self.file_path, "正在下载封面大图...")
                cover_url = detail.get("cover_url")
                if cover_url:
                    cover_bytes = self._download_image_bytes(cover_url, timeout=10)
                    if cover_bytes:
                        if self.is_cancelled:
                            self.signals.finished.emit(self.file_path, "cancelled")
                            return
                        with open(os.path.join(target_folder, "poster.jpg"), "wb") as f:
                            f.write(cover_bytes)
                        # NFO 引用了 fanart.jpg，必须真实落盘一份
                        with open(os.path.join(target_folder, "fanart.jpg"), "wb") as f:
                            f.write(cover_bytes)

                # 6. 下载样品预览图 (根据偏好设置控制)
                thumbnails = detail.get("thumbnail_images", [])
                if thumbnails and self.download_samples:
                    if self.is_cancelled:
                        self.signals.finished.emit(self.file_path, "cancelled")
                        return
                    self.signals.progress.emit(self.file_path, f"正在下载预览图 (0/{len(thumbnails)})...")
                    extrafanart_dir = os.path.join(target_folder, "extrafanart")
                    os.makedirs(extrafanart_dir, exist_ok=True)
                    
                    import concurrent.futures

                    def download_image(args):
                        idx, img_url = args
                        if self.is_cancelled:
                            return False
                        try:
                            img_bytes = self._download_image_bytes(img_url, timeout=8)
                            if img_bytes:
                                if self.is_cancelled:
                                    return False
                                img_path = os.path.join(extrafanart_dir, f"fanart{idx+1}.jpg")
                                with open(img_path, "wb") as f:
                                    f.write(img_bytes)
                                return True
                        except Exception as img_err:
                            log.error(f"下载剧照失败 {img_url}: {img_err}")
                        return False

                    completed = 0
                    executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
                    try:
                        tasks = {executor.submit(download_image, (idx, img_url)): idx for idx, img_url in enumerate(thumbnails)}
                        for future in concurrent.futures.as_completed(tasks):
                            if self.is_cancelled:
                                break
                            completed += 1
                            self.signals.progress.emit(self.file_path, f"正在下载预览图 ({completed}/{len(thumbnails)})...")
                    finally:
                        executor.shutdown(wait=not self.is_cancelled, cancel_futures=True)

                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return

                # 记录撤销日志（虚拟任务无文件移动也记录，撤销时只清元数据）
                undo_journal.save(self.code, {
                    "code": self.code,
                    "file_path": self.file_path,
                    "target_folder": target_folder,
                    "moves": [list(m) for m in journal_moves],
                })

                self.signals.finished.emit(self.file_path, "success")

            except Exception as e:
                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return
                log.exception("整理任务执行异常 (%s)", self.file_path)
                
                err_msg = str(e)
                if isinstance(e, OSError):
                    if e.errno == 30:
                        err_msg = "磁盘已变为只读挂载状态，请重新插拔或检查读写权限"
                    elif e.errno == 22:
                        err_msg = "文件名过长或路径格式不受当前磁盘文件系统支持"
                    elif e.errno in (1, 13):
                        if "创建目标文件夹失败" in str(e):
                            err_msg = str(e)
                        else:
                            err_msg = "无写入权限或文件正被其他程序(如播放器/下载器)锁定占用"
                self.signals.finished.emit(self.file_path, f"整理异常: {err_msg}")
        finally:
            self.signals.finished_worker.emit(self)
