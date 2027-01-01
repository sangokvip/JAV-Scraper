import os
import shutil
import tempfile
from lib.logger import get_logger

log = get_logger(__name__)

SUBTITLE_EXTENSIONS = ('.srt', '.ass', '.ssa', '.vtt', '.sub')

def find_matching_subtitles(video_path: str) -> list:
    """
    检索同文件夹下与视频文件前缀名相匹配的外挂字幕文件。
    例如：视频为 ABC-123.mp4，匹配 ABC-123.zh-CN.srt, ABC-123.ass 等。
    """
    if not video_path or not os.path.exists(video_path):
        return []
    
    dir_name = os.path.dirname(video_path)
    video_filename = os.path.basename(video_path)
    video_base, _ = os.path.splitext(video_filename)
    video_base_lower = video_base.lower()
    
    subtitles = []
    try:
        for entry in os.listdir(dir_name):
            entry_path = os.path.join(dir_name, entry)
            if not os.path.isfile(entry_path):
                continue
            
            entry_lower = entry.lower()
            if entry_lower.endswith(SUBTITLE_EXTENSIONS):
                # 字幕基本名必须与视频基本名完全一致，或后接 "."（语言后缀），
                # 避免 ABC-1 误匹配 ABC-12 的字幕
                entry_base, _ = os.path.splitext(entry)
                entry_base_lower = entry_base.lower()
                if entry_base_lower == video_base_lower or \
                        entry_base_lower.startswith(video_base_lower + '.'):
                    subtitles.append(entry_path)
    except Exception as e:
        log.error(f"扫描外挂字幕文件失败: {e}")
        
    return subtitles

def move_and_rename_subtitles(video_path: str, target_video_path: str, subtitles: list) -> list:
    """
    将匹配的外挂字幕同步移动并命名到与新视频文件对应的名称和目录下，保留字幕的语言后缀。
    返回 [(原路径, 新路径), ...]，供整理撤销日志记账。
    """
    moved_subs = []
    video_base_old, _ = os.path.splitext(os.path.basename(video_path))
    video_base_new, _ = os.path.splitext(os.path.basename(target_video_path))
    target_dir = os.path.dirname(target_video_path)
    
    for sub_path in subtitles:
        if not os.path.exists(sub_path):
            continue
        
        sub_filename = os.path.basename(sub_path)
        sub_ext = os.path.splitext(sub_filename)[1]
        
        # 截取语言或特殊标记后缀部分 (例如: ABC-123.zh-CN.srt 截取得到 .zh-CN)
        prefix_len = len(video_base_old)
        sub_base_old, _ = os.path.splitext(sub_filename)
        lang_suffix = sub_base_old[prefix_len:]
        
        target_sub_name = f"{video_base_new}{lang_suffix}{sub_ext}"
        target_sub_path = os.path.join(target_dir, target_sub_name)
        
        if os.path.abspath(sub_path) != os.path.abspath(target_sub_path):
            # 区分「同名冲突」与「大小写不敏感文件系统上的仅大小写重命名」
            same_file_case_change = False
            if os.path.exists(target_sub_path):
                try:
                    same_file_case_change = os.path.samefile(sub_path, target_sub_path)
                except OSError:
                    same_file_case_change = False
                if not same_file_case_change:
                    log.info(f"目标字幕已存在，跳过: {target_sub_path}")
                    continue
            try:
                if same_file_case_change:
                    tmp_case = target_sub_path + ".case_tmp"
                    os.rename(sub_path, tmp_case)
                    os.rename(tmp_case, target_sub_path)
                else:
                    os.rename(sub_path, target_sub_path)
                moved_subs.append((sub_path, target_sub_path))
            except Exception:
                tmp_path = None
                try:
                    # 跨盘降级：先写同目录临时文件再原子替换，失败时清理残件
                    fd, tmp_path = tempfile.mkstemp(dir=target_dir, prefix=".sub_tmp_")
                    os.close(fd)
                    shutil.copyfile(sub_path, tmp_path)
                    os.replace(tmp_path, target_sub_path)
                    tmp_path = None
                    os.remove(sub_path)
                    moved_subs.append((sub_path, target_sub_path))
                except Exception as e:
                    if tmp_path and os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
                    log.error(f"字幕文件移动重命名失败 {sub_path} -> {target_sub_path}: {e}")
                    
    return moved_subs
