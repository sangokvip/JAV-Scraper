"""
生成 macOS DMG 安装窗口的 Retina 高清引导背景图（Meadow 暖白金视觉体系）。
输出尺寸：1320x840 @ 144 DPI（对应 Finder 逻辑窗口 660x420）。
"""
import os
import sys
from PIL import Image, ImageDraw, ImageFont

W, H = 1320, 840  # 2x Retina 对应 660x420 逻辑窗口


def _load_font(size: int, bold: bool = False):
    candidates = (
        [
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/PingFang.ttc",
        ]
        if bold
        else [
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/STHeiti Light.ttc",
            "/System/Library/Fonts/PingFang.ttc",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                index = 1 if bold and path.endswith("Hiragino Sans GB.ttc") else 0
                return ImageFont.truetype(path, size=size, index=index)
            except Exception:
                try:
                    return ImageFont.truetype(path, size=size)
                except Exception:
                    continue
    return ImageFont.load_default()


def generate_dmg_background(output_path: str):
    img = Image.new("RGB", (W, H), "#F8FAFC")
    draw = ImageDraw.Draw(img)

    # 1. 柔和暖白竖向微渐变背景 (#FFFFFF -> #F2F5F9)
    for y in range(H):
        t = y / (H - 1)
        r = int(255 + (242 - 255) * t)
        g = int(255 + (245 - 255) * t)
        b = int(255 + (249 - 255) * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b))

    # 顶部极细落日橙红装饰条
    draw.rectangle([(0, 0), (W, 8)], fill="#FF5924")

    # 2. 顶部标题与引导副标题
    title_font = _load_font(44, bold=True)
    sub_font = _load_font(26, bold=False)
    tip_font = _load_font(20, bold=False)

    title_text = "JAV SCRAPER"
    tb = draw.textbbox((0, 0), title_text, font=title_font)
    tw = tb[2] - tb[0]
    draw.text(((W - tw) / 2, 54), title_text, fill="#1A1C2E", font=title_font)

    sub_text = "将应用图标拖动至右侧「应用程序」文件夹即可完成安装"
    sb = draw.textbbox((0, 0), sub_text, font=sub_font)
    sw = sb[2] - sb[0]
    draw.text(((W - sw) / 2, 118), sub_text, fill="#64748B", font=sub_font)

    # 3. 左右两个柔和圆角定位卡片（精准对齐 Finder 图标坐标 (175,215) 与 (485,215) → 2x: (350,430) 与 (970,430)）
    card_w, card_h = 340, 340
    left_cx, right_cx, cy = 350, 970, 445
    for cx in (left_cx, right_cx):
        x0, y0 = cx - card_w // 2, cy - card_h // 2
        x1, y1 = cx + card_w // 2, cy + card_h // 2
        # 轻量投影感外框 + 纯白卡片
        draw.rounded_rectangle([(x0, y0 + 4), (x1, y1 + 4)], radius=40, fill="#E8EEF5")
        draw.rounded_rectangle(
            [(x0, y0), (x1, y1)],
            radius=40,
            fill="#FFFFFF",
            outline="#E2E8F0",
            width=3,
        )

    # 4. 正中央落日橙红圆形引导箭头
    acx, acy = W // 2, cy
    r_outer = 58
    draw.ellipse(
        [(acx - r_outer, acy - r_outer), (acx + r_outer, acy + r_outer)],
        fill="#FFF1EC",
        outline="#FFD5C7",
        width=3,
    )
    # 箭头主干与尖端（饱满圆润）
    arrow_color = "#FF5924"
    draw.line([(acx - 26, acy), (acx + 22, acy)], fill=arrow_color, width=10)
    draw.polygon(
        [(acx + 8, acy - 20), (acx + 30, acy), (acx + 8, acy + 20)],
        fill=arrow_color,
    )

    # 5. 底部首次打开放行提示
    tip_text = "首次打开若遇系统安全提示，请前往「系统设置 → 隐私与安全性」点击「仍要打开」"
    tipb = draw.textbbox((0, 0), tip_text, font=tip_font)
    tipw = tipb[2] - tipb[0]
    draw.text(((W - tipw) / 2, H - 72), tip_text, fill="#94A3B8", font=tip_font)

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    img.save(output_path, format="PNG", dpi=(144, 144))


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "dmg_background.png"
    generate_dmg_background(out)
    print(f"DMG background generated: {out}")
