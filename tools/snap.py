"""抓取远端导播台状态与监视画面（用于远程巡检）。

用法：python tools/snap.py [host:port] [输出目录] [用户名:密码]
账号密码也可用环境变量 SWITCH_AUTH 提供（页面已加登录认证）。
"""

import base64
import json
import os
import sys
import urllib.request

host = sys.argv[1] if len(sys.argv) > 1 else "192.168.20.102:8765"
base = f"http://{host}"
out = sys.argv[2] if len(sys.argv) > 2 else "."
auth = (sys.argv[3] if len(sys.argv) > 3 else os.environ.get("SWITCH_AUTH") or "").strip()

HEAD = {}
if auth:
    HEAD["Authorization"] = "Basic " + base64.b64encode(auth.encode()).decode()


def get(url, timeout=8, limit=None):
    req = urllib.request.Request(url, headers=HEAD)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit) if limit else r.read()


st = json.loads(get(base + "/api/state"))
print(f"PGM={st['sources'][st['pgm']]['name']}  PVW={st['sources'][st['pvw']]['name']}")
for s in st["sources"]:
    extra = ""
    if s.get("kind") == "file":
        extra = f"  {'待机首帧' if s.get('standby') else ('暂停' if s.get('paused') else '播放中')} {s.get('position')}/{s.get('duration')}s"
    print(f"  {s['id']:<6}{s['state']:<9}{s['fps']:>5}fps  {s['device']}{extra}")
print(f"输出: {st['output']['state']}  录制: {st['output']['file']}  {st['output']['elapsed']}s")
print(f"性能: 慢帧 {st['perf']['slow_ticks']}/{st['perf']['ticks']}  丢帧 {st['output']['dropped']}")

for name in ("pgm", "pvw", "mv"):
    try:
        data = get(f"{base}/stream/{name}.mjpg", timeout=10, limit=120_000)
        start = data.find(b"\xff\xd8")
        end = data.find(b"\xff\xd9", start) + 2
        path = f"{out}/remote_{name}.jpg"
        open(path, "wb").write(data[start:end])
        print(f"已保存 {path} ({end-start} B)")
    except Exception as exc:  # noqa: BLE001
        print(f"{name} 抓取失败: {exc}")