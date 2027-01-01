import os
import json
import shutil
import tempfile

from config import PROJECT_ROOT
from gui import task_status
from lib.logger import get_logger

log = get_logger(__name__)

DEFAULT_BACKUP_PATH = os.path.abspath(
    os.path.join(PROJECT_ROOT, "tasks_backup.json")
)


def _atomic_dump(obj, filepath: str):
    """
    原子写 JSON：使用唯一临时文件 + fsync + os.replace，
    备份 .bak 时采用复制而非移走主文件，保证主文件永不断档。
    """
    parent_dir = os.path.dirname(os.path.abspath(filepath))
    os.makedirs(parent_dir, exist_ok=True)

    if os.path.exists(filepath):
        bak_tmp = None
        try:
            fd, bak_tmp = tempfile.mkstemp(dir=parent_dir, prefix=".bak_", suffix=".tmp")
            os.close(fd)
            shutil.copy2(filepath, bak_tmp)
            os.replace(bak_tmp, filepath + ".bak")
            bak_tmp = None
        except Exception as e:
            log.warning("轮转备份 .bak 失败 (%s): %s", filepath, e)
            if bak_tmp and os.path.exists(bak_tmp):
                try:
                    os.remove(bak_tmp)
                except OSError:
                    pass

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=parent_dir,
            prefix=os.path.basename(filepath) + ".", suffix=".tmp", delete=False
        ) as f:
            tmp_path = f.name
            json.dump(obj, f, ensure_ascii=False, indent=4)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, filepath)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _load_json_with_fallback(filepath: str):
    """
    读主文件，损坏/缺失时回退 .bak。两者都不可用返回 None。
    """
    for candidate in (filepath, filepath + ".bak"):
        if not os.path.exists(candidate):
            continue
        try:
            with open(candidate, "r", encoding="utf-8") as f:
                data = json.load(f)
            if candidate.endswith(".bak"):
                log.info(f"主备份文件损坏，已从 {os.path.basename(candidate)} 回退恢复")
            return data
        except Exception as e:
            log.error(f"加载 {os.path.basename(candidate)} 失败: {e}")
    return None

def save_tasks_backup(task_files: dict, filepath: str = DEFAULT_BACKUP_PATH):
    """
    将当前所有的任务信息（排队、刮削、整理状态）序列化写入本地 JSON 中。
    
    Args:
        task_files: 任务字典
        filepath: 备份保存路径
    """
    try:
        # 序列化去除不可序列化的对象（如 QRunnable 实例）
        serializable_tasks = {}
        for fp, info in task_files.items():
            serializable_tasks[fp] = {
                "code": info.get("code", ""),
                "row": info.get("row", 0),
                "status": info.get("status", task_status.WAITING),
                "detail": info.get("detail"),
                "extra_files": info.get("extra_files", [])
            }
            
        _atomic_dump(serializable_tasks, filepath)
    except Exception as e:
        log.error(f"保存任务备份失败: {e}")

def load_tasks_backup(filepath: str = DEFAULT_BACKUP_PATH) -> dict:
    """
    自本地载入上一期退出/中断时未处理完的任务备份列表并恢复。
    
    Args:
        filepath: 备份保存路径
        
    Returns:
        恢复出的任务字典，不存在时返回空字典 {}
    """
    data = _load_json_with_fallback(filepath)
    if data is None:
        return {}

    try:
        # 验证载入结构合理性并清理物理不存在的普通文件
        restored_tasks = {}
        for fp, info in data.items():
            # 虚拟手动番号不受本地物理路径检验限制，本地文件需要进行有效性过滤
            if fp.startswith("__virtual__:") or os.path.exists(fp):
                restored_tasks[fp] = {
                    "code": info.get("code", ""),
                    "row": info.get("row", 0),
                    "status": info.get("status", task_status.WAITING),
                    "detail": info.get("detail"),
                    "extra_files": info.get("extra_files", [])
                }
        return restored_tasks
    except Exception as e:
        log.error(f"加载任务备份失败: {e}")
        return {}

DEFAULT_SETTINGS_PATH = os.path.abspath(
    os.path.join(PROJECT_ROOT, "settings_backup.json")
)

def save_settings_backup(settings: dict, filepath: str = DEFAULT_SETTINGS_PATH):
    """
    保存轻量系统设置（如保存目标路径）至本地 JSON。
    """
    try:
        _atomic_dump(settings, filepath)
    except Exception as e:
        log.error(f"保存设置失败: {e}")

def load_settings_backup(filepath: str = DEFAULT_SETTINGS_PATH) -> dict:
    """
    读取本地已存在的系统设置，不存在时返回空字典 {}。
    """
    data = _load_json_with_fallback(filepath)
    return data if isinstance(data, dict) else {}

