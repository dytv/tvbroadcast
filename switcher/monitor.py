"""码流监测：把 PGM 编好的流单独出一路给控制端（HTTP-FLV），
界面上显示这个地址，控制端用 VLC / ffplay / 手机播放器打开就能看播出画面，
顺便在导播台里给一个小窗预览，确认这一路码流是通的。

预览也走同一条 PGM 码流（从 relay 订阅后转成低码率 MJPEG），
不再另外起编码，只多一路 480 宽 5fps 的转码，CPU 开销很小。
"""

from __future__ import annotations

import subprocess
import threading
import time

from .source import FFMPEG

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"

PREVIEW_ARGS = ["-an", "-sn", "-dn", "-vf", "fps=5,scale=480:-2",
                "-q:v", "6", "-f", "mjpeg", "pipe:1"]


class MonitorFeed:
    """PGM 监测流的预览（480 宽、5fps、MJPEG）。"""

    def __init__(self, relay_getter=None):
        self._get_relay = relay_getter
        self.on = False
        self.frame = b""
        self.frame_at = 0.0
        self.err = ""
        self._stop = threading.Event()
        self._thread = None
        self._sub = None
        self._lock = threading.Lock()

    def start(self):
        if self.on:
            return True
        self.on = True
        self.err = ""
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="mon", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self.on = False
        self._stop.set()
        sub, self._sub = self._sub, None
        if sub is not None:
            try:
                relay = self._get_relay()
                if relay is not None:
                    relay.remove(sub)
            except Exception:
                pass
        self.frame = b""

    def alive(self):
        return bool(self.frame) and (time.time() - self.frame_at) < 4.0

    def _loop(self):
        while self.on and not self._stop.is_set():
            relay = self._get_relay()
            if relay is None:
                time.sleep(1.0)
                continue
            sub = relay.add("PGM监测预览", out_args=PREVIEW_ARGS, capture=True)
            self._sub = sub
            q = sub["out_q"]
            buf = b""
            try:
                while self.on and not self._stop.is_set():
                    try:
                        chunk = q.get(timeout=2.0)
                    except Exception:
                        if not self.on:
                            break
                        continue
                    buf += chunk
                    while True:
                        a = buf.find(SOI)
                        if a < 0:
                            buf = b""
                            break
                        b = buf.find(EOI, a + 2)
                        if b < 0:
                            buf = buf[a:]
                            break
                        jpg = buf[a:b + 2]
                        buf = buf[b + 2:]
                        with self._lock:
                            self.frame = jpg
                            self.frame_at = time.time()
                    if len(buf) > 8 * 1024 * 1024:
                        buf = b""
            except Exception as exc:  # noqa: BLE001
                self.err = str(exc)
            finally:
                self._sub = None
                try:
                    relay.remove(sub)
                except Exception:
                    pass
            if self.on and not self._stop.is_set():
                time.sleep(1.5)

    def frame_bytes(self):
        with self._lock:
            return self.frame


class MonitorHub:
    """PGM 监测：一条码流地址 + 一个预览窗。"""

    def __init__(self, relay_getter=None):
        self.feed = MonitorFeed(relay_getter)

    def open(self):
        return self.feed.start()

    def close(self):
        self.feed.stop()
        return True

    def frame(self, _i=0):
        return self.feed.frame_bytes()

    def status(self, urls=None):
        f = self.feed
        return {
            "on": f.on,
            "alive": f.alive(),
            "err": f.err,
            "urls": list(urls or []),
        }

    def stop(self):
        self.feed.stop()