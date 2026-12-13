"""一键部署到远端导播主机（rsync 的替代：sftp 逐个上传）。

用法：python tools/deploy.py [--restart]
默认上传到 ~/switcher，可选重启服务。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ssh import connect, put, run  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REMOTE = "switcher"

FILES = [
    "switcher/__init__.py",
    "switcher/__main__.py",
    "switcher/source.py",
    "switcher/overlay.py",
    "switcher/engine.py",
    "switcher/output.py",
    "switcher/monitor.py",
    "switcher/server.py",
    "switcher/ui/index.html",
    "tools/selftest.py",
]
# 只在远端还没有配置时上传（避免覆盖运行时改动：网络地址、字幕槽位等）
BOOTSTRAP = ["config.json"]
DIRS = ["media", "assets"]


def main():
    restart = "--restart" in sys.argv
    cli = connect()
    try:
        run(cli, f"mkdir -p ~/{REMOTE}/recordings ~/{REMOTE}/media ~/{REMOTE}/assets "
                 f"~/{REMOTE}/switcher/ui ~/{REMOTE}/tools")
        for rel in FILES:
            local = os.path.join(ROOT, rel)
            if not os.path.exists(local):
                print(f"跳过（本地缺失）: {rel}")
                continue
            put(cli, local, f"{REMOTE}/{rel}")
            print(f"↑ {rel}")
        for rel in BOOTSTRAP:
            local = os.path.join(ROOT, rel)
            if not os.path.exists(local):
                continue
            r = run(cli, f"[ -f ~/{REMOTE}/{rel} ] && echo exists || echo missing")
            if "missing" in r:
                put(cli, local, f"{REMOTE}/{rel}")
                print(f"↑ {rel}（首次初始化）")
            else:
                print(f"= {rel}（保留远端现有配置）")
        for d in DIRS:
            p = os.path.join(ROOT, d)
            if not os.path.isdir(p):
                continue
            for name in os.listdir(p):
                local = os.path.join(p, name)
                if os.path.isfile(local):
                    put(cli, local, f"{REMOTE}/{d}/{name}")
                    print(f"↑ {d}/{name}")

        # 远端没有播放素材时，生成两段测试片（真实使用时替换成节目文件即可）
        run(cli, "cd ~/switcher && "
                 "[ -f media/vtr1.mp4 ] || ffmpeg -hide_banner -loglevel error -y "
                 "-f lavfi -i testsrc2=size=1280x720:rate=25 "
                 "-f lavfi -i sine=frequency=320:sample_rate=48000 -t 30 "
                 "-c:v libx264 -preset veryfast -pix_fmt yuv420p -c:a aac -shortest media/vtr1.mp4; "
                 "[ -f media/vtr2.mp4 ] || ffmpeg -hide_banner -loglevel error -y "
                 "-f lavfi -i smptehdbars=size=1280x720:rate=25 "
                 "-f lavfi -i sine=frequency=520:sample_rate=48000 -t 30 "
                 "-c:v libx264 -preset veryfast -pix_fmt yuv420p -c:a aac -shortest media/vtr2.mp4; "
                 "ls -lh media/", timeout=180)

        if restart:
            run(cli, "pkill -f 'python3 -m switcher' ; sleep 1; "
                     "cd ~/switcher && nohup python3 -m switcher > switcher.log 2>&1 & sleep 6; "
                     "tail -20 ~/switcher/switcher.log")
        print("部署完成")
    finally:
        cli.close()


if __name__ == "__main__":
    main()