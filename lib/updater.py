"""
软件内自动更新核心引擎（无 Qt 依赖，便于独立测试）。

职责：
1. 查询 GitHub Releases API 最新版本并匹配当前平台/架构安装包
2. 流式下载安装包（支持进度回调与取消）并做 SHA-256 完整性校验
3. 针对 macOS (.dmg) / Windows (.zip) 启动独立的外部替换重启脚本；
   若当前安装目录无写权限或处于源码运行态，自动降级为打开安装包/目录。
"""
import hashlib
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile
from typing import Callable, Dict, Optional, Tuple

import requests

import config
from lib.logger import get_logger

log = get_logger(__name__)

GITHUB_REPO = "sangokvip/JAV-Scraper"
LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
CHECKSUM_ASSET_NAME = "SHA256SUMS.txt"


def parse_version(ver: str) -> Tuple[int, ...]:
    """将 'v2.3.2' / '2.4.0' 解析为可比较的整数元组。"""
    if not ver:
        return (0,)
    cleaned = str(ver).strip().lstrip("vV")
    nums = re.findall(r"\d+", cleaned.split("-", 1)[0])
    return tuple(int(n) for n in nums) if nums else (0,)


def is_newer_version(latest: str, current: str) -> bool:
    """判断 latest 是否严格高于 current。"""
    v_new = list(parse_version(latest))
    v_cur = list(parse_version(current))
    max_len = max(len(v_new), len(v_cur))
    v_new.extend([0] * (max_len - len(v_new)))
    v_cur.extend([0] * (max_len - len(v_cur)))
    return tuple(v_new) > tuple(v_cur)


def current_asset_suffix(sys_platform: str = None, machine: str = None) -> Optional[str]:
    """返回当前平台与芯片架构对应的 Release 安装包后缀。"""
    plat = sys_platform or sys.platform
    arch = (machine or platform.machine() or "").lower()
    if plat == "darwin":
        if arch in ("arm64", "aarch64"):
            return "_macOS_arm64.dmg"
        return "_macOS_x86_64.dmg"
    if plat == "win32":
        return "_windows_x64.zip"
    return None


def fetch_latest_release(proxies: Optional[dict] = None, timeout: int = 10) -> Dict:
    """查询 GitHub 最新 Release 并解析适配当前平台的安装包信息。"""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"JAV-Scraper/{config.APP_VERSION}",
    }
    resp = requests.get(LATEST_RELEASE_API, headers=headers, proxies=proxies, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()

    tag_name = str(data.get("tag_name") or "").strip()
    version = tag_name.lstrip("vV")
    assets = data.get("assets") or []
    suffix = current_asset_suffix()

    matched_asset = None
    checksums_url = ""
    for asset in assets:
        name = str(asset.get("name") or "")
        dl_url = str(asset.get("browser_download_url") or "")
        if name == CHECKSUM_ASSET_NAME and dl_url:
            checksums_url = dl_url
        if suffix and name.endswith(suffix) and dl_url:
            matched_asset = asset

    return {
        "tag_name": tag_name,
        "version": version,
        "name": str(data.get("name") or tag_name),
        "release_notes": str(data.get("body") or "").strip(),
        "html_url": str(data.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases"),
        "asset_name": str(matched_asset.get("name") or "") if matched_asset else "",
        "download_url": str(matched_asset.get("browser_download_url") or "") if matched_asset else "",
        "asset_size": int(matched_asset.get("size") or 0) if matched_asset else 0,
        "checksums_url": checksums_url,
    }


def parse_sha256sums(text: str) -> Dict[str, str]:
    """解析标准 sha256sum 输出（`<64位hex>  <filename>`）为 {filename: hex}。"""
    result = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^([a-fA-F0-9]{64})\s+\*?(.+)$", line)
        if m:
            digest = m.group(1).lower()
            filename = os.path.basename(m.group(2).strip())
            result[filename] = digest
    return result


def verify_file_sha256(filepath: str, expected_hex: str) -> bool:
    """校验文件 SHA-256 摘要是否与预期一致。"""
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower() == expected_hex.strip().lower()


def download_file(
    url: str,
    dest_path: str,
    proxies: Optional[dict] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout: int = 30,
) -> str:
    """流式下载文件到 dest_path，支持进度回调与中途取消。"""
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    tmp_path = dest_path + ".part"
    headers = {"User-Agent": f"JAV-Scraper/{config.APP_VERSION}"}
    try:
        with requests.get(url, headers=headers, proxies=proxies, stream=True, timeout=timeout) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            downloaded = 0
            with open(tmp_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=256 * 1024):
                    if cancel_check and cancel_check():
                        raise InterruptedError("用户已取消下载")
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        progress_cb(downloaded, total)
        os.replace(tmp_path, dest_path)
        return dest_path
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def get_frozen_install_target() -> Optional[str]:
    """
    返回当前打包态程序的安装目标路径：
    - macOS: `.../JAV SCRAPER.app`
    - Windows: `.../JAV SCRAPER`（含 .exe 的安装目录）
    - 源码开发态返回 None
    """
    if not getattr(sys, "frozen", False):
        return None
    exe = os.path.realpath(sys.executable)
    if sys.platform == "darwin":
        marker = ".app/Contents/MacOS/"
        idx = exe.find(marker)
        if idx != -1:
            return exe[: idx + 4]
        return None
    if sys.platform == "win32":
        return os.path.dirname(exe)
    return None


def _is_path_writable(target_path: str) -> bool:
    """检查目标路径及其父目录是否可写（判断是否支持原地静默替换）。"""
    parent = os.path.dirname(os.path.abspath(target_path))
    return os.access(parent, os.W_OK) and (not os.path.exists(target_path) or os.access(target_path, os.W_OK))


def _open_fallback_mac(dmg_path: str) -> Tuple[bool, str]:
    subprocess.Popen(["open", "--", os.path.abspath(dmg_path)])
    return False, "当前安装目录无写权限或位于只读位置，已自动打开安装包，请手动拖入「应用程序」覆盖安装。"


def _apply_mac_update(dmg_path: str, app_path: Optional[str]) -> Tuple[bool, str]:
    # 非打包态、位于 /Volumes/ 只读镜像或无写权限时，自动降级为打开 DMG
    if not app_path or app_path.startswith("/Volumes/") or not _is_path_writable(app_path):
        return _open_fallback_mac(dmg_path)

    mount_point = tempfile.mkdtemp(prefix="jav_scraper_mnt_")
    attach = subprocess.run(
        ["hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", mount_point, dmg_path],
        capture_output=True, text=True, timeout=60,
    )
    if attach.returncode != 0:
        log.warning("挂载 DMG 失败，降级为手动打开: %s", attach.stderr)
        shutil.rmtree(mount_point, ignore_errors=True)
        return _open_fallback_mac(dmg_path)

    new_app = None
    for entry in os.listdir(mount_point):
        if entry.endswith(".app"):
            new_app = os.path.join(mount_point, entry)
            break
    if not new_app:
        subprocess.run(["hdiutil", "detach", mount_point, "-quiet"], capture_output=True)
        shutil.rmtree(mount_point, ignore_errors=True)
        return _open_fallback_mac(dmg_path)

    pid = os.getpid()
    backup_app = app_path + ".old_bak"
    script_fd, script_path = tempfile.mkstemp(prefix="jav_scraper_upd_", suffix=".sh")
    script_body = f"""#!/bin/sh
PID={pid}
APP={shlex.quote(app_path)}
BAK={shlex.quote(backup_app)}
NEW_APP={shlex.quote(new_app)}
MNT={shlex.quote(mount_point)}
DMG={shlex.quote(dmg_path)}
SELF={shlex.quote(script_path)}

for i in $(seq 1 60); do
    kill -0 "$PID" 2>/dev/null || break
    sleep 0.5
done

rm -rf "$BAK"
if mv "$APP" "$BAK"; then
    if ditto "$NEW_APP" "$APP"; then
        xattr -dr com.apple.quarantine "$APP" 2>/dev/null || true
        rm -rf "$BAK"
    else
        mv "$BAK" "$APP" 2>/dev/null || true
    fi
fi

hdiutil detach "$MNT" -quiet 2>/dev/null || true
rmdir "$MNT" 2>/dev/null || true
rm -f "$DMG" "$SELF"
open -n "$APP"
"""
    with os.fdopen(script_fd, "w", encoding="utf-8") as f:
        f.write(script_body)
    os.chmod(script_path, 0o700)
    subprocess.Popen(["/bin/sh", script_path], start_new_session=True)
    return True, "正在退出并自动替换安装新版本，稍后将自动重启..."


def _apply_win_update(zip_path: str, install_dir: Optional[str]) -> Tuple[bool, str]:
    extract_dir = tempfile.mkdtemp(prefix="jav_scraper_upd_")
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(extract_dir)

    src_dir = extract_dir
    for root, _dirs, files in os.walk(extract_dir):
        if "JAV SCRAPER.exe" in files:
            src_dir = root
            break

    if not install_dir or not _is_path_writable(install_dir):
        os.startfile(src_dir)
        return False, "当前安装目录无写权限或为源码运行态，已打开新版本文件夹，请手动覆盖。"

    pid = os.getpid()
    exe_path = os.path.join(install_dir, "JAV SCRAPER.exe")
    bat_fd, bat_path = tempfile.mkstemp(prefix="jav_scraper_upd_", suffix=".bat")
    bat_body = f"""@echo off
chcp 65001 >nul
:waitloop
tasklist /FI "PID eq {pid}" 2>NUL | find /I "{pid}" >NUL
if "%ERRORLEVEL%"=="0" (
    timeout /t 1 /nobreak >NUL
    goto waitloop
)
robocopy "{src_dir}" "{install_dir}" /E /IS /IT /NFL /NDL /NJH /NJS >NUL
start "" "{exe_path}"
rmdir /S /Q "{extract_dir}" 2>NUL
del /F /Q "{zip_path}" 2>NUL
del /F /Q "%~f0" 2>NUL
"""
    with os.fdopen(bat_fd, "w", encoding="utf-8") as f:
        f.write(bat_body)
    subprocess.Popen(["cmd", "/c", bat_path], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return True, "正在退出并自动替换安装新版本，稍后将自动重启..."


def apply_update_and_restart(installer_path: str) -> Tuple[bool, str]:
    """
    执行更新安装。
    返回 (should_quit_now, message)：
    - should_quit_now=True 表示已启动后台替换脚本，调用方应立即退出当前应用。
    - should_quit_now=False 表示已降级为手动打开安装包/文件夹，应用无需退出。
    """
    target = get_frozen_install_target()
    if sys.platform == "darwin":
        return _apply_mac_update(installer_path, target)
    if sys.platform == "win32":
        return _apply_win_update(installer_path, target)
    return False, f"安装包已下载至：{installer_path}"
