"""P1 加固回归测试：番号提取边界、NFO 控制字符清洗、模板字节限长、空目录防误删、JAVDB 封面/片商与播放服务同步绑定。"""
import os
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup

from lib.code_extractor import extract_code
from lib.nfo_generator import generate_nfo
from helpers.template_helper import clean_path_component, format_target_path
from gui.folder_cleaner import clean_empty_parent_dirs, remove_empty_dir
from javdb_api import JavdbAPI


def test_code_extractor_underscore_and_resolution_tags():
    assert extract_code("site_WAAA-705.mp4") == "WAAA-705"
    assert extract_code("1080p_SSIS-123.mp4") == "SSIS-123"
    assert extract_code("[FHD1080] WAAA-705.mp4") == "WAAA-705"
    assert extract_code("FHD1080_MIDA-583.mkv") == "MIDA-583"


def test_nfo_generator_strips_illegal_xml_control_chars(tmp_path):
    nfo_path = tmp_path / "WAAA-705.nfo"
    generate_nfo({
        "code": "WAAA-705",
        "title": "标题\x00含非法\x0b控制符\x1f测试",
        "date": "2026-01-01",
        "studio": None,
        "series": "合集\x08名",
        "tags": ["中文字幕\x0c", None],
        "actors": ["演员A\x01"],
        "plot": "简介\x02内容",
        "rating": 8.6,
    }, str(nfo_path))
    tree = ET.parse(str(nfo_path))
    root = tree.getroot()
    assert "含非法控制符测试" in root.findtext("title")
    assert root.findtext("studio") == ""
    assert root.findtext("rating") == "8.6"


def test_template_helper_reserved_with_space_and_utf8_bytes(tmp_path):
    assert clean_path_component("CON .txt").startswith("_")
    long_actor = "演" * 100  # 300 UTF-8 字节
    target = format_target_path(
        "{actor}/{[code]} {title}",
        str(tmp_path),
        "WAAA-705",
        {"actors": [long_actor], "title": "测试标题"},
    )
    rel_parts = os.path.relpath(target, str(tmp_path)).split(os.sep)
    assert all(len(p.encode("utf-8")) <= 200 for p in rel_parts)


def test_folder_cleaner_skips_symlink_and_handles_case_junk(tmp_path):
    real_dir = tmp_path / "real_video_dir_12345"
    real_dir.mkdir()
    (real_dir / "thumbs.db").write_text("junk", encoding="utf-8")

    link_dir = tmp_path / "link_video_dir_12345"
    os.symlink(str(real_dir), str(link_dir))

    candidates = clean_empty_parent_dirs([str(real_dir), str(link_dir)])
    assert str(real_dir) in candidates
    assert str(link_dir) not in candidates
    assert remove_empty_dir(str(link_dir)) is False
    assert remove_empty_dir(str(real_dir)) is True
    assert not real_dir.exists()


def test_javdb_extracts_cover_and_maker():
    html = """
    <div class="video-meta-panel">
      <div class="column-video-cover"><img class="video-cover" src="//c0.jdbstatic.com/covers/waaa705.jpg"></div>
      <div class="panel-block"><strong>片商:</strong><a href="/makers/x">WANZ</a></div>
      <div class="panel-block"><strong>系列:</strong><a href="/series/y">精选系列</a></div>
    </div>
    """
    soup = BeautifulSoup(html, "lxml")
    api = JavdbAPI()
    assert api._extract_cover(soup) == "https://c0.jdbstatic.com/covers/waaa705.jpg"
    assert api._extract_maker(soup) == "WANZ"
