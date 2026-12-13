#!/usr/bin/env bash
# 八路直播导播系统 —— Ubuntu/Debian 一键安装脚本
#
#   用法：sudo bash install.sh [安装目录，默认 /home/$SUDO_USER/switcher]
#
# 做的事：装系统依赖 → 建目录 → 拷程序 → 生成配置 → 装 systemd 服务 → 启动
# 前置条件：已把整个项目目录解压/克隆到本机（脚本就在项目根）
# 注意：采集卡驱动（LXV4L2D_QP0203）不在这里装，见 docs/INSTALL.md 第 3 节

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "请用 sudo 运行：sudo bash install.sh" >&2
  exit 1
fi

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-dytv}"
DEST="${1:-/home/$RUN_USER/switcher}"

echo "==> 程序源：$SRC"
echo "==> 安装到：$DEST（运行用户 $RUN_USER）"

echo "==> 安装系统依赖"
apt-get update
apt-get install -y --no-install-recommends \
  ffmpeg python3 python3-numpy python3-pil qrencode \
  fonts-noto-cjk fonts-wqy-zenhei alsa-utils v4l-utils

echo "==> 建目录"
mkdir -p "$DEST"/{assets/uploads,assets/audio,assets/video,media,recordings}
chown -R "$RUN_USER":"$RUN_USER" "$DEST"

echo "==> 拷贝程序"
rm -rf "$DEST/switcher"
cp -r "$SRC/switcher" "$DEST/"
cp -r "$SRC/tools" "$DEST/" 2>/dev/null || true
if [[ ! -f "$DEST/config.json" ]]; then
  cp "$SRC/config.example.json" "$DEST/config.json"
  chown "$RUN_USER":"$RUN_USER" "$DEST/config.json"
  echo "    已生成 config.json（默认账号 admin / admin888，登录后请在【维护】里改）"
else
  echo "    已存在 config.json，保留不覆盖"
fi

echo "==> 安装 systemd 服务"
sed -e "s#/home/dytv/switcher#$DEST#g" \
    -e "s#^User=.*#User=$RUN_USER#" \
    "$SRC/deploy/switcher.service" > /etc/systemd/system/switcher.service
systemctl daemon-reload
systemctl enable switcher
systemctl restart switcher

sleep 3
systemctl --no-pager --lines=8 status switcher || true
echo
echo "==> 完成。浏览器打开 http://<本机IP>:8765 进入导播台"
echo "    若采集卡不可用，先按 docs/INSTALL.md 第 3 节装驱动"