#!/bin/bash
set -e
# 自动化打包脚本 (macOS)
# 确保安装全部运行依赖与打包工具
python3 -m pip install -r requirements.txt
python3 -m pip install Pillow pyinstaller

# 生成最新图标
python3 convert_icon.py

# 确保默认配置文件存在（不打包 cookies.json 以防泄露个人凭证）
if [ ! -f third_party_config.json ]; then
  echo '{"default_adapter": "javdb", "adapters": {"javdb": {"enabled": true, "domain_index": 0}}}' > third_party_config.json
fi

# 调用 pyinstaller 进行打包 (使用已定制 Info.plist 的 spec 配置文件以注入 macOS 隐私权限描述)
# 用 python3 -m 方式调用，不依赖 pyinstaller 命令是否在 PATH 中
python3 -m PyInstaller --noconfirm "JAV_SCRAPER_mac.spec"

echo "macOS 打包成功，打包文件生成于 dist/ 目录。"
