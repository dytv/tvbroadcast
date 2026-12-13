"""启动入口：python -m switcher [--config config.json] [--demo] [--no-browser]"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sys
import threading
import time
import webbrowser

from .engine import Switcher
from .server import serve

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_config(path):
    with open(path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg["_base_dir"] = os.path.dirname(os.path.abspath(path)) or BASE
    cfg["_path"] = os.path.abspath(path)
    return cfg


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def banner(cfg):
    print("=" * 62)
    print("  八路直播导播系统  v1.0  (4×SDI + 2×播放 + 2×网络 · 纯软件切换)")
    print("=" * 62)
    v = cfg["video"]
    print(f"  输出规格   {v['width']}x{v['height']} @ {v['fps']}fps  {v.get('bitrate','')}")
    print(f"  录制目录   {os.path.abspath(cfg['output']['record_dir'])}")
    rtmp = cfg["output"].get("rtmp") or ""
    print(f"  推流地址   {rtmp or '未配置（仅本地录制）'}")
    print("-" * 62)
    for i, s in enumerate(cfg["sources"], 1):
        dev = s.get("device") or s.get("input") or ""
        print(f"  [{i}] {s['name']:<16} {s.get('input_type','v4l2'):<6} {dev}")
    print("-" * 62)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(BASE, "config.json"))
    ap.add_argument("--demo", action="store_true", help="用内置测试信号启动（无采集卡时）")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    if args.demo:
        args.config = os.path.join(BASE, "config.demo.json")

    cfg = load_config(args.config)
    banner(cfg)

    # systemd / kill 发来的 SIGTERM 也要走同一条优雅退出路径，否则录像不会封装成 MP4
    def _on_term(signum, frame):
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _on_term)
    except (ValueError, OSError):
        pass

    engine = Switcher(cfg)
    httpd, hub = serve(engine, cfg)

    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    engine.start()

    port = cfg.get("server", {}).get("port", 8765)
    ip = lan_ip()
    print(f"  导播台地址 http://{ip}:{port}   (本机 http://127.0.0.1:{port})")
    print("  按 Ctrl+C 停止" .replace(" .", "."))
    print("=" * 62)

    if cfg.get("server", {}).get("open_browser") and not args.no_browser:
        threading.Thread(target=lambda: (time.sleep(1.2),
                                         webbrowser.open(f"http://127.0.0.1:{port}")),
                         daemon=True).start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n停止中：正在结束编码并封装 MP4 ...")
        httpd.shutdown()
        engine.stop()
        hub.stop()
        out = engine.out
        if out.mp4_path and os.path.exists(out.mp4_path):
            print(f"已保存：{out.mp4_path}")
        print("已退出。")


if __name__ == "__main__":
    main()