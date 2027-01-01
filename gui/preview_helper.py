"""右侧预览面板与通用输入解析纯工具函数（从 Controller 解耦）。"""
import html
import os
import re


def wrap_break(text: str) -> str:
    """在无空格长路径/符号处插入零宽断行符，防止 QLabel 撑爆容器。"""
    if not text:
        return ""
    for ch in ("/", "\\", "_", ":"):
        text = text.replace(ch, ch + "\u200b")
    return text


def parse_size_mb(size_str) -> float:
    """将 '5.27GB' / '800MB' 等磁力大小文本解析为 MB 浮点数用于排序。"""
    if not size_str:
        return 0.0
    s = str(size_str).upper().strip()
    match = re.match(r'^(\d+(?:\.\d+)?)\s*(TB|GB|MB|KB|B|T|G|M|K)?', s)
    if not match:
        return 0.0
    num = float(match.group(1))
    unit = match.group(2) or 'MB'
    if unit in ('TB', 'T'):
        return num * 1024.0 * 1024.0
    if unit in ('GB', 'G'):
        return num * 1024.0
    if unit in ('KB', 'K'):
        return num / 1024.0
    if unit == 'B':
        return num / (1024.0 * 1024.0)
    return num


def parse_cookie_input_to_dict(cookie_str: str) -> dict:
    """解析 Cookie 字符串；兼容标准 k=v; ... 与裸 _jdb_session 值。"""
    raw = str(cookie_str or "").strip()
    if not raw:
        return {}
    cookies_dict = {}
    for item in raw.split(";"):
        item = item.strip()
        if "=" in item:
            k, v = item.split("=", 1)
            k, v = k.strip(), v.strip()
            if k:
                cookies_dict[k] = v
    if not cookies_dict:
        cookies_dict["_jdb_session"] = raw
    return cookies_dict


def build_local_title_html(filepath: str) -> str:
    """构造未刮削本地影片的右侧标题 HTML。"""
    safe_name = html.escape(os.path.basename(filepath))
    return (
        f"<div style='margin-top: 10px;'>"
        f"  <span style='color: #748297; font-size: 11px; font-weight: bold; background-color: #F0F2F5; padding: 2px 6px; border-radius: 3px;'>本地影片</span>"
        f"  <div style='color: #1A1C2E; font-size: 13px; font-weight: bold; margin-top: 6px; line-height: 1.35;'>{wrap_break(safe_name)}</div>"
        f"</div>"
    )


def build_detail_title_html(code: str, title: str) -> str:
    """构造已刮削影片的番号胶囊与标题 HTML。"""
    return (
        f"<div style='margin-top: 10px;'>"
        f"  <span style='color: #FF5924; font-size: 11px; font-weight: bold; background-color: #FFF1F1; padding: 3px 10px; border-radius: 12px; border: 1.5px solid #FF5924;'>{html.escape(str(code))}</span>"
        f"  <div style='color: #1A1C2E; font-family: Lora, Georgia, serif; font-style: italic; font-size: 15px; font-weight: 500; margin-top: 10px; line-height: 1.35;'>{html.escape(str(title))}</div>"
        f"</div>"
    )
