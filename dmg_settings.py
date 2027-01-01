"""dmgbuild 配置文件：生成 660x420 Meadow 暖白金视觉引导安装 DMG。"""
import os

format = "UDZO"
compression_level = 9

files = ["dist/JAV SCRAPER.app"]
symlinks = {"Applications": "/Applications"}

if os.path.exists("icon.icns"):
    icon = "icon.icns"

background = "dmg_temp/background.png"

show_status_bar = False
show_tab_view = False
show_toolbar = False
show_pathbar = False
show_sidebar = False

# 逻辑尺寸 660x420（与 1320x840 @ 144DPI 背景图 1:1 匹配）
window_rect = ((200, 120), (660, 420))
default_view = "icon-view"
arrange_by = None
grid_offset = (0, 0)
grid_spacing = 100
scroll_position = (0, 0)
label_pos = "bottom"
text_size = 13
icon_size = 108

icon_locations = {
    "JAV SCRAPER.app": (175, 212),
    "Applications": (485, 212),
}
