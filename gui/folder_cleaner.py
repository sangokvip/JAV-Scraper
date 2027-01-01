import os
from lib.logger import get_logger

log = get_logger(__name__)

_JUNK_FILES_LOWER = {".ds_store", "thumbs.db"}


def _norm_key(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _is_sensitive_or_root(abs_pdir: str, sensitive_keys: set) -> bool:
    if os.path.islink(abs_pdir) or os.path.ismount(abs_pdir):
        return True
    is_fs_root = os.path.dirname(abs_pdir) == abs_pdir
    if is_fs_root or len(abs_pdir) <= 10:
        return True
    return _norm_key(abs_pdir) in sensitive_keys


def _build_sensitive_keys() -> set:
    user_home = os.path.expanduser("~")
    candidates = [
        "/",
        user_home,
        os.path.join(user_home, "Desktop"),
        os.path.join(user_home, "Documents"),
        os.path.join(user_home, "Downloads"),
        os.path.join(user_home, "Movies"),
        os.path.join(user_home, "Videos"),
        os.path.join(user_home, "Pictures"),
        os.path.join(user_home, "Music"),
        "/Volumes",
    ]
    return {_norm_key(p) for p in candidates}


def clean_empty_parent_dirs(parent_dirs) -> list[str]:
    """
    盘点被移动影片的原父目录。如果它们变为空（或仅有垃圾隐藏文件），
    且不是系统、挂载点、符号链接或用户的敏感路径，则加入待清理列表返回。
    """
    empty_dirs = []
    sensitive_keys = _build_sensitive_keys()
    
    for pdir in parent_dirs:
        if not pdir:
            continue
            
        abs_pdir = os.path.abspath(pdir)
        
        if not os.path.exists(abs_pdir) or not os.path.isdir(abs_pdir):
            continue
            
        if _is_sensitive_or_root(abs_pdir, sensitive_keys):
            continue
            
        try:
            items = os.listdir(abs_pdir)
            remaining = [item for item in items if item.lower() not in _JUNK_FILES_LOWER]
            if not remaining:
                empty_dirs.append(abs_pdir)
        except Exception as e:
            log.error(f"检查文件夹空状态失败 {abs_pdir}: {e}")

    return empty_dirs


def remove_empty_dir(pdir: str) -> bool:
    """
    安全删除一个"空"目录：先复检非敏感/非符号链接且确实无有效文件，再清理垃圾文件并 rmdir。
    """
    try:
        abs_pdir = os.path.abspath(pdir)
        if not os.path.isdir(abs_pdir) or _is_sensitive_or_root(abs_pdir, _build_sensitive_keys()):
            return False
        items = os.listdir(abs_pdir)
        remaining = [item for item in items if item.lower() not in _JUNK_FILES_LOWER]
        if remaining:
            return False
        for item in items:
            if item.lower() in _JUNK_FILES_LOWER:
                os.remove(os.path.join(abs_pdir, item))
        os.rmdir(abs_pdir)
        return True
    except Exception as e:
        log.error(f"删除文件夹失败 {pdir}: {e}")
        return False
