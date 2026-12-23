"""端到端自检：用内置测试信号完整跑一遍切换、转场、键控、录制、监视画面。

用法：bash tools/ci-media.sh（自动生成测试素材）
不依赖任何采集卡，可在任何装了 ffmpeg 的机器上验证整条链路。
"""

from __future__ import annotations

import base64
import secrets
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from switcher.engine import Switcher          # noqa: E402
from switcher.server import Handler, serve            # noqa: E402

PORT = 8766
PASSWORD = secrets.token_urlsafe(24)
AUTH = "Basic " + base64.b64encode(f"test:{PASSWORD}".encode()).decode()
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✓ " if cond else "  ✗ ") + name + (f"  [{detail}]" if detail else ""))
    return bool(cond)


def api(path, body=None):
    url = f"http://127.0.0.1:{PORT}{path}"
    # /api/state 是 GET，其余接口一律 POST（即使没有参数也要带空 JSON 体）
    data = None if path == "/api/state" else json.dumps(body or {}).encode()
    if os.environ.get("SWITCHER_DEBUG"):
        print(f"  · {path} {body}", flush=True)
    req = urllib.request.Request(url, data=data,
                                 headers={"Authorization": AUTH, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read().decode())


def fetch_stream(name, nbytes=80_000):
    url = f"http://127.0.0.1:{PORT}/stream/{name}.mjpg"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": AUTH}), timeout=8) as r:
        ctype = r.headers.get("Content-Type", "")
        data = r.read(nbytes)
    return ctype, data


def main():
    import faulthandler
    faulthandler.enable()
    faulthandler.dump_traceback_later(int(os.environ.get("WATCHDOG", "75")), repeat=True)
    cfg_path = os.path.join(ROOT, "config.demo.json")
    if "--config" in sys.argv:
        cfg_path = sys.argv[sys.argv.index("--config") + 1]
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    cfg["_base_dir"] = ROOT
    salt = secrets.token_hex(8)
    cfg["auth"] = {"user": "test", "salt": salt, "hash": Handler._pw_hash(salt, PASSWORD),
                   "token": secrets.token_hex(8)}
    cfg["server"]["host"] = "127.0.0.1"
    cfg["server"]["port"] = PORT
    cfg["server"]["open_browser"] = False
    cfg["output"]["record_dir"] = os.path.join(ROOT, "recordings", "_selftest")

    print("启动引擎（读取 %s）..." % os.path.basename(cfg_path))
    engine = Switcher(cfg)
    httpd, hub = serve(engine, cfg)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    t0 = time.time()
    engine.start()

    try:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/state", timeout=5):
                check("匿名请求被拒绝", False)
        except urllib.error.HTTPError as exc:
            check("匿名请求被拒绝", exc.code == 401, str(exc.code))
        api("/api/record", {"on": True})
        time.sleep(5)
        st = api("/api/state")
        ok = len(st["sources"]) == len(cfg["sources"]) > 0 and all(
            src["state"] == "live" or (
                src["kind"] == "file" and src["state"] == "paused" and src["standby"]
                and src["duration"] > 0 and not src["error"]
            ) for src in st["sources"]
        )
        detail = ", ".join(f"{s['id']}:{s['state']}:{s['fps']}fps" for s in st["sources"])
        check(f"采集与播放信号全部就绪（{len(st['sources'])} 路）", ok, detail)
        check("主输出编码器运行中", st["output"]["state"] == "running", st["output"]["state"])

        # 1) 硬切
        api("/api/pgm", {"i": 1})
        time.sleep(0.6)
        st = api("/api/state")
        check("硬切 PGM -> CAM2", st["pgm"] == 1, f"pgm={st['pgm']}")

        # 2) 叠化
        api("/api/pvw", {"i": 2})
        api("/api/transition", {"type": "mix", "duration": 2.0})
        api("/api/auto")
        time.sleep(0.4)
        mid = api("/api/state")["transition"]
        check("MIX 转场进行中", mid["active"] and 0 < mid["progress"] < 1,
              f"progress={mid['progress']}")
        time.sleep(2.2)
        st = api("/api/state")
        check("MIX 转场完成并落到 CAM3", st["pgm"] == 2 and not st["transition"]["active"],
              f"pgm={st['pgm']}")

        # 3) 黑场转场
        api("/api/pvw", {"i": 3})
        api("/api/transition", {"type": "dip", "duration": 0.8})
        api("/api/auto")
        time.sleep(1.2)
        st = api("/api/state")
        check("DIP 转场落到 CAM4", st["pgm"] == 3, f"pgm={st['pgm']}")

        # 4) 划像
        api("/api/pvw", {"i": 0})
        api("/api/transition", {"type": "wipe", "duration": 0.6})
        api("/api/auto")
        time.sleep(1.0)
        st = api("/api/state")
        check("WIPE 转场回到 CAM1", st["pgm"] == 0, f"pgm={st['pgm']}")

        # 5) 键控包装
        api("/api/l3", {"title": "四机位电视直播导播系统", "sub": "纯软件切换 · 采集卡输入"})
        api("/api/key", {"name": "l3", "on": True})
        api("/api/key", {"name": "clock", "on": True})
        api("/api/key", {"name": "logo", "on": True})
        time.sleep(0.8)
        st = api("/api/state")
        check("字幕条/时钟/台标键控已开启", all(st["keys"][key] for key in ("l3", "clock", "logo")),
              f"keys={st['keys']}")

        # 6) 字幕叠加
        api("/api/subtitle", {"on": True, "text": "现在播出：东营海上风电装备产业园"})
        st = api("/api/state")
        check("字幕已叠加", st["subtitle"]["on"] and st["subtitle"]["text"])

        # 7) 视频播放控制
        vtr_idx = [i for i, s in enumerate(st["sources"]) if s["id"] == "VTR1"][0]
        api("/api/vtr", {"i": vtr_idx, "action": "play"})
        time.sleep(1.5)
        api("/api/vtr", {"i": vtr_idx, "action": "pause"})
        time.sleep(0.6)
        p1 = api("/api/state")["sources"][vtr_idx]
        time.sleep(1.2)
        p2 = api("/api/state")["sources"][vtr_idx]
        check("VTR 暂停后画面冻结", p1["paused"] and p1["position"] > 0 and abs(p2["position"] - p1["position"]) < 0.25,
              f"{p1['position']}s -> {p2['position']}s")
        api("/api/vtr", {"i": vtr_idx, "action": "restart"})
        time.sleep(1.5)
        p3 = api("/api/state")["sources"][vtr_idx]
        check("VTR 重播回到片头", (not p3["paused"]) and p3["position"] < 2.5, f"pos={p3['position']}s")

        # 8) 淡黑
        api("/api/ftb", {"on": True})
        time.sleep(0.9)
        check("FTB 淡黑已触发", api("/api/state")["ftb"] is True)
        api("/api/ftb", {"on": False})

        # 7) 监视画面
        for name in ("pgm", "pvw", "mv"):
            try:
                ctype, data = fetch_stream(name)
                ok = "multipart" in ctype and data.count(b"\xff\xd8") >= 1
                check(f"MJPEG {name} 推流正常", ok, f"{len(data)}B")
            except Exception as exc:  # noqa: BLE001
                check(f"MJPEG {name} 推流正常", False, str(exc))

        # 8) 音频链路
        st = api("/api/state")
        check("音频混音链路建立", st["output"]["audio"] is True)

        time.sleep(2)
        st = api("/api/state")
        # 性能只做观测：本机演示环境要跑 8 路合成信号，不能代表生产机的真实负载
        api("/api/record", {"on": False})
        perf = st["perf"]
        slow_pct = 100.0 * perf["slow_ticks"] / max(1, perf["ticks"])
        print(f"  · 性能观测：慢帧 {perf['slow_ticks']}/{perf['ticks']} ({slow_pct:.0f}%)，"
              f"编码丢帧 {st['output']['dropped']}")
    finally:
        elapsed = time.time() - t0
        print("\n停止并封装录像 ...")
        httpd.shutdown()
        engine.stop()
        hub.stop()
        time.sleep(0.5)

    mp4 = engine.out.mp4_path
    check("录像文件已生成", os.path.exists(mp4), mp4)
    if os.path.exists(mp4):
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration,size:stream=codec_name,width,height,avg_frame_rate,channels",
             "-of", "json", mp4], capture_output=True, text=True)
        info = json.loads(probe.stdout or "{}")
        dur = float(info.get("format", {}).get("duration", 0))
        v = [s for s in info.get("streams", []) if s.get("codec_name") == "h264"]
        a = [s for s in info.get("streams", []) if s.get("codec_name") == "aac"]
        check("录像时长与运行时长基本一致", dur > elapsed * 0.6,
              f"{dur:.1f}s / 墙钟 {elapsed:.1f}s（丢帧越多时长越短）")
        check("录像含 H.264 画面轨", bool(v),
              f"{v[0]['width']}x{v[0]['height']}@{v[0]['avg_frame_rate']}" if v else "无")
        check("录像含 AAC 音频轨", bool(a), f"{a[0]['channels']}ch" if a else "无")

    ok = sum(1 for _, r, _ in RESULTS if r)
    print(f"\n结果：{ok}/{len(RESULTS)} 项通过" + ("  —— 全链路正常" if ok == len(RESULTS) else ""))
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())