import os
import re
import tempfile
import xml.etree.ElementTree as ET
import xml.dom.minidom as minidom

_ILLEGAL_XML_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]')


def _xml_text(val) -> str:
    """将任意值安全转换为合法 XML 1.0 字符串，剔除会导致 ExpatError 的控制字符。"""
    if val is None:
        return ""
    return _ILLEGAL_XML_RE.sub("", str(val))


def generate_nfo(data: dict, output_path: str):
    root = ET.Element("movie")
    
    code = _xml_text(data.get('code', ''))
    title = _xml_text(data.get('title', ''))
    # 标题
    title_val = f"[{code}] {title}"
    ET.SubElement(root, "title").text = title_val
    ET.SubElement(root, "originaltitle").text = title
    
    # 番号 ID
    uniqueid = ET.SubElement(root, "uniqueid", type="num", default="true")
    uniqueid.text = code
    if data.get("javdb_id"):
        javdb_uid = ET.SubElement(root, "uniqueid", type="javdb")
        javdb_uid.text = _xml_text(data["javdb_id"])

    # 发行日期
    date = _xml_text(data.get("date", ""))
    ET.SubElement(root, "premiered").text = date
    ET.SubElement(root, "releasedate").text = date
    if len(date) >= 4 and date[:4].isdigit():
        ET.SubElement(root, "year").text = date[:4]

    # 评分（10 分制）
    if data.get("rating"):
        ET.SubElement(root, "rating").text = _xml_text(data["rating"])
    
    # 片商
    ET.SubElement(root, "studio").text = _xml_text(data.get("studio", ""))

    # 系列 → <set>（Kodi/Jellyfin 的合集字段，勿与片商混写）
    series = _xml_text(data.get("series", ""))
    if series:
        set_el = ET.SubElement(root, "set")
        ET.SubElement(set_el, "name").text = series

    # 标签：genre 只放前 5 个主类别（javdb 单片可有 20+ 标签，
    # 全塞 genre 会淹没媒体库的类型筛选），完整列表进 tag
    tags = [_xml_text(t) for t in (data.get("tags") or []) if _xml_text(t)]
    for tag in tags[:5]:
        ET.SubElement(root, "genre").text = tag
    for tag in tags:
        ET.SubElement(root, "tag").text = tag
        
    # 演员
    for actor_name in (data.get("actors") or []):
        clean_actor = _xml_text(actor_name)
        if not clean_actor:
            continue
        actor_el = ET.SubElement(root, "actor")
        ET.SubElement(actor_el, "name").text = clean_actor
        ET.SubElement(actor_el, "role").text = "Actor"
        
    # 简介
    ET.SubElement(root, "plot").text = _xml_text(data.get("plot", ""))

    # 预告片
    if data.get("trailer"):
        ET.SubElement(root, "trailer").text = _xml_text(data["trailer"])
    
    # 海报/背景图：顶层 <poster>/<fanart> 兼容部分刮削器，
    # <art> 包裹的写法才是 Kodi movie.nfo 标准，两者都写
    ET.SubElement(root, "poster").text = "poster.jpg"
    fanart_el = ET.SubElement(root, "fanart")
    ET.SubElement(fanart_el, "thumb").text = "fanart.jpg"
    art_el = ET.SubElement(root, "art")
    ET.SubElement(art_el, "poster").text = "poster.jpg"
    ET.SubElement(art_el, "fanart").text = "fanart.jpg"
    
    # 美化 XML 输出并原子落盘
    raw_xml = ET.tostring(root, encoding="utf-8")
    parsed = minidom.parseString(raw_xml)
    pretty_xml = parsed.toprettyxml(indent="  ", encoding="utf-8")
    
    parent_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(parent_dir, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=parent_dir, prefix=".nfo_", suffix=".tmp", delete=False) as f:
            tmp_path = f.name
            f.write(pretty_xml)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, output_path)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
