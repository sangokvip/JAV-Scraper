#!/bin/bash
# 自动化打包精致 DMG 脚本 (macOS)
# 使用 dmgbuild 纯 Python 写入 .DS_Store 布局与 Retina 引导背景，不依赖 Finder/AppleScript，CI 100% 稳定
set -e

APP_NAME="JAV SCRAPER"
VOL_NAME="${APP_NAME} Installer"
DMG_NAME="${DMG_NAME:-JAV_SCRAPER_macOS.dmg}"
DIST_DIR="dist"
TEMP_DIR="dmg_temp"

echo "开始构建精致 DMG 安装包..."

if [ ! -d "${DIST_DIR}/${APP_NAME}.app" ]; then
  echo "错误: 未找到 ${DIST_DIR}/${APP_NAME}.app，请先运行 build_mac.sh 打包应用程序。"
  exit 1
fi

python3 -c "import dmgbuild" 2>/dev/null || python3 -m pip install -q dmgbuild

rm -rf "${TEMP_DIR}" "${DIST_DIR}/${DMG_NAME}"
mkdir -p "${TEMP_DIR}"

echo "1. 生成 Retina 引导背景图..."
python3 generate_dmg_bg.py "${TEMP_DIR}/background.png"

echo "2. 使用 dmgbuild 写入 Finder 布局并打包压缩 DMG..."
python3 -m dmgbuild -s dmg_settings.py "${VOL_NAME}" "${DIST_DIR}/${DMG_NAME}"

echo "3. 清理临时文件..."
rm -rf "${TEMP_DIR}"

echo "=============================================="
echo "精致 DMG 构建成功！输出路径: ${DIST_DIR}/${DMG_NAME}"
echo "=============================================="
