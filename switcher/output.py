"""PGM 输出：编码、录制、推流。

视频走 stdin 管道（rawvideo），音频因为 Windows 上无法同时开两个管道，
统一走本地 TCP（Python 作服务端，ffmpeg 主动连接），Linux 同样可用。
封装用 MPEG-TS（断电/崩溃不会损坏文件），停机后再无损转封装成 MP4。
"""

from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
from collections import deque
from queue import Queue

from .source import FFMPEG, _popen


def _double_bitrate(rate: str) -> str:
    """把 '6000k' / '6M' / '6000000' 统一换成两倍的 'k' 记法，用作 x264 bufsize。"""
    s = str(rate).strip().lower()
    try:
        if s.endswith("k"):
            return f"{int(float(s[:-1]) * 2)}k"
        if s.endswith("m"):
            return f"{int(float(s[:-1]) * 2000)}k"
        return f"{int(float(s) / 500)}k"
    except ValueError:
        return "12000k"


class AudioFeed:
    """本地 TCP 音频喂给编码器。"""

    def __init__(self, rate=48000, channels=2):
        self.rate = rate
        self.channels = channels
        self.q = Queue(maxsize=5)      # 约 0.2 秒，够吸收抖动，又不会让声音滞后画面
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(2)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self.connected = False
        threading.Thread(target=self._accept, name="audio-feed", daemon=True).start()

    def _accept(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self.connected = True
            try:
                # 发送缓冲压到 32KB（约 170ms）：内核里堆不下几秒钟的旧声音
                try:
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32768)
                except Exception:  # noqa: BLE001
                    pass
                conn.settimeout(0.5)
                while not self._stop.is_set():
                    try:
                        data = self.q.get(timeout=0.5)
                    except Exception:
                        continue
                    if data is None:
                        break
                    try:
                        conn.sendall(data)
                    except socket.timeout:
                        # 编码器没跟上：这一块丢掉，绝不把旧声音越积越多
                        try:
                            while True:
                                self.q.get_nowait()
                        except Exception:  # noqa: BLE001
                            pass
            except Exception:
                pass
            finally:
                self.connected = False
                try:
                    conn.close()
                except Exception:
                    pass

    def write(self, data: bytes):
        try:
            self.q.put_nowait(data)
        except Exception:
            try:
                self.q.get_nowait()
                self.q.put_nowait(data)
            except Exception:
                pass

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except Exception:
            pass


def _split_flv(buf: bytes):
    """把 FLV 字节流切成完整 tag，返回 (tags, 剩余不完整部分)。"""
    tags = []
    i = 0
    n = len(buf)
    while n - i >= 11:
        size = int.from_bytes(buf[i + 1:i + 4], "big")
        total = 11 + size + 4
        if n - i < total:
            break
        tags.append(bytes(buf[i:i + total]))
        i += total
    return tags, bytes(buf[i:])


class FlvRelay:
    """PGM 的 FLV 流分发器：主编码器始终往这里吐流，每路推流是独立进程，开关互不影响。"""

    def __init__(self):
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(4)
        self.port = self._srv.getsockname()[1]
        self._subs = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._header = b""
        self._pending = b""
        self._rest = b""
        # 中途加入的订阅者（录制、后来打开的推流）拿不到流的开头，
        # 必须补发 metadata 与音视频 sequence header，否则解码器不知道分辨率/SPS
        self._meta = b""
        self._vseq = b""
        self._aseq = b""
        self.source_ok = False
        threading.Thread(target=self._accept, name="flv-relay", daemon=True).start()

    # ---------- 接收主编码器的流 ----------
    def _accept(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            threading.Thread(target=self._read, args=(conn,), daemon=True).start()

    def _read(self, conn):
        conn.settimeout(15)
        self.source_ok = True
        try:
            while not self._stop.is_set():
                data = conn.recv(65536)
                if not data:
                    break
                if not self._header:
                    data = self._pending + data
                    if len(data) < 13:
                        self._pending = data
                        continue
                    self._header, data, self._pending = data[:13], data[13:], b""
                tags, self._rest = _split_flv(self._rest + data)
                if not tags:
                    continue
                for t in tags:            # 记住 sequence header，供后加入的订阅者补发
                    if len(t) > 12:
                        if t[0] == 0x12 and not self._meta:
                            self._meta = t
                        elif t[0] == 0x09 and t[12] == 0:
                            self._vseq = t
                        elif t[0] == 0x08 and t[12] == 0:
                            self._aseq = t
                with self._lock:
                    subs = list(self._subs)
                for s in subs:
                    for t in tags:
                        try:
                            s["q"].put_nowait(t)
                        except Exception:
                            s["dropped"] += 1
        except Exception:
            pass
        finally:
            self.source_ok = False
            try:
                conn.close()
            except Exception:
                pass

    # ---------- 订阅（推流 / 录制） ----------
    def add(self, url, out_args=None, capture=False):
        """url 仅用于状态显示；out_args 可指定这条订阅自己的 ffmpeg 输出参数。
        capture=True 时把 ffmpeg 的 stdout 收进队列（给控制端监听音频用）。"""
        sub = {"url": url, "proc": None, "q": Queue(maxsize=800),
               "out_q": Queue(maxsize=600) if capture else None,
               "capture": bool(capture),
               "dropped": 0, "on": True, "log": deque(maxlen=8),
               "args": list(out_args) if out_args else ["-c", "copy", "-f", "flv", url]}
        with self._lock:
            self._subs.append(sub)
        threading.Thread(target=self._pump, args=(sub,), daemon=True).start()
        return sub

    def remove(self, sub):
        sub["on"] = False
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)
        proc = sub.get("proc")
        if proc:
            try:
                proc.stdin.close()        # 先让它把尾巴写完
            except Exception:
                pass
            try:
                proc.wait(timeout=2.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass

    def _pump(self, sub):
        started = False
        while sub["on"] and not self._stop.is_set():
            proc = sub.get("proc")
            if proc is None or proc.poll() is not None:
                if proc is not None:
                    time.sleep(1.5)      # 断了稍等再重连
                try:
                    proc = subprocess.Popen(
                        [FFMPEG, "-hide_banner", "-loglevel", "warning", "-y",
                         "-fflags", "+nobuffer", "-analyzeduration", "1000000",
                         "-probesize", "500000",
                         "-f", "flv", "-i", "pipe:0"] + sub["args"],
                        stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                        stdout=subprocess.PIPE if sub.get("capture") else None,
                        bufsize=0)
                except Exception:
                    time.sleep(3)
                    continue
                sub["proc"] = proc
                threading.Thread(target=self._drain_sub, args=(sub, proc), daemon=True).start()
                if sub.get("capture"):
                    threading.Thread(target=self._drain_out, args=(sub, proc), daemon=True).start()
                started = True
                head = self._header + self._meta + self._vseq + self._aseq
                if head:                  # 补 FLV 头 + 元数据 + 音视频 sequence header
                    try:
                        proc.stdin.write(head)
                    except Exception:
                        pass
            try:
                data = sub["q"].get(timeout=1.0)
            except Exception:
                continue
            try:
                proc.stdin.write(data)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                sub["proc"] = None

    def _drain_sub(self, sub, proc):
        try:
            for line in proc.stderr:
                txt = line.decode("utf-8", "ignore").strip()
                if txt:
                    sub["log"].append(txt)
        except Exception:
            pass

    def _drain_out(self, sub, proc):
        """读 ffmpeg 的 stdout（控制端监听用的 MP3 流）。"""
        q = sub.get("out_q")
        try:
            while sub["on"]:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                if q is None:
                    continue
                try:
                    q.put(chunk, timeout=1.0)
                except Exception:
                    pass          # 没人听就丢弃，不能拖慢 ffmpeg
        except Exception:
            pass

    # ---------- 状态 ----------
    def info(self, sub):
        proc = sub.get("proc")
        return {"url": sub["url"], "alive": bool(proc and proc.poll() is None),
                "dropped": sub["dropped"], "queued": sub["q"].qsize()}

    def stop(self):
        self._stop.set()
        with self._lock:
            subs, self._subs = list(self._subs), []
        for s in subs:
            self.remove(s)
        try:
            self._srv.close()
        except Exception:
            pass


class AudioTap:
    """控制端监听：从 PGM 流里抽出音频转成 MP3，浏览器 <audio> 直接播。
    只起一路编码，多个浏览器共享，避免每个客户端一个 ffmpeg。"""

    MP3_ARGS = ["-vn", "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "44100", "-ac", "2",
                "-f", "mp3", "pipe:1"]

    def __init__(self, relay_getter):
        self._get_relay = relay_getter
        self.clients = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._sub = None

    def subscribe(self):
        q = Queue(maxsize=240)
        with self._lock:
            self.clients.append(q)
            self._stop.clear()
            if not (self._thread and self._thread.is_alive()):
                self._thread = threading.Thread(target=self._loop, name="audio-tap", daemon=True)
                self._thread.start()
        return q

    def unsubscribe(self, q):
        with self._lock:
            if q in self.clients:
                self.clients.remove(q)
            nobody = not self.clients
        if nobody:
            self._stop.set()

    def _loop(self):
        while not self._stop.is_set():
            with self._lock:
                if not self.clients:
                    return
            relay = self._get_relay()
            if relay is None:
                time.sleep(1.0)
                continue
            sub = relay.add("控制端监听", out_args=self.MP3_ARGS, capture=True)
            self._sub = sub
            q = sub["out_q"]
            try:
                while not self._stop.is_set():
                    if not self.clients:
                        return
                    try:
                        data = q.get(timeout=2.0)
                    except Exception:
                        proc = sub.get("proc")
                        if proc is not None and proc.poll() is not None:
                            break            # 编码器退出，重新接一条
                        continue
                    with self._lock:
                        cs = list(self.clients)
                    for c in cs:
                        try:
                            c.put_nowait(data)
                        except Exception:
                            pass
            finally:
                try:
                    relay.remove(sub)
                except Exception:
                    pass
                self._sub = None


def _push_args(url):
    """按地址协议选封装：rtmp/http 走 flv，srt/udp 走 mpegts，rtsp 走 rtsp/tcp。"""
    url = (url or "").strip()
    u = url.lower()
    if u.startswith("rtsp"):
        return ["-c", "copy", "-f", "rtsp", "-rtsp_transport", "tcp", url]
    if u.startswith("srt") or u.startswith("udp") or u.startswith("mpegts"):
        return ["-c", "copy", "-f", "mpegts", url]
    return ["-c", "copy", "-f", "flv", url]


class ProgramOutput:
    def __init__(self, cfg):
        v = cfg["video"]
        self.w = int(v["width"])
        self.h = int(v["height"])
        self.fps = int(v["fps"])
        self.bitrate = v.get("bitrate", "6000k")
        self.preset = v.get("preset", "veryfast")
        self.gop = int(self.fps * float(v.get("gop_seconds", 2)))

        out = cfg.get("output", {})
        self.record_dir = out.get("record_dir", "recordings")
        # 支持 3 路并行推流：配置里可以是字符串，也可以是 3 项列表
        raw = out.get("rtmps") or out.get("rtmp") or ""
        if isinstance(raw, str):
            raw = [raw]
        urls = [str(u or "").strip() for u in raw][:3]
        while len(urls) < 3:
            urls.append("")
        self.rtmps = urls
        self.rtmp = urls[0]
        # 每路推流的开关（有地址即默认开），运行中可单独开关
        push = out.get("push_on")
        if not isinstance(push, list) or len(push) != 3:
            push = [bool(u) for u in self.rtmps]
        self.push_on = [bool(x) for x in push]
        self.relay = None
        self._push_subs = [None, None, None]
        self.rec_sub = None
        self.rec_path = ""
        self.auto_record = bool(out.get("auto_record", False))

        a = cfg.get("audio", {})
        self.audio_enabled = bool(a.get("enabled", True))
        self.rate = int(a.get("sample_rate", 48000))
        self.channels = int(a.get("channels", 2))

        self._proc = None
        self._vq = Queue(maxsize=12)      # 约 0.5 秒，够吸收合成抖动，不会丢帧丢出时间差
        self._thread = None
        self._reader = None
        self._stop = threading.Event()
        self._log = deque(maxlen=30)

        self.feed = None
        self.state = "stopped"
        self.recording = False
        self.ts_path = ""
        self.mp4_path = ""
        self.started_at = 0.0
        self.frames = 0
        self.dropped = 0

    # ---------------- 生命周期 ----------------
    def start(self):
        """起 PGM 编码器（推流底座）。**不自动录制**，要录由 start_record() 单开一路订阅。"""
        os.makedirs(self.record_dir, exist_ok=True)
        self.ts_path = ""
        self.mp4_path = ""

        if self.audio_enabled:
            self.feed = AudioFeed(self.rate, self.channels)

        cmd = [FFMPEG, "-hide_banner", "-loglevel", "warning", "-y",
               "-f", "rawvideo", "-pix_fmt", "bgr24",
               "-s", f"{self.w}x{self.h}", "-r", str(self.fps), "-i", "pipe:0"]
        if self.feed:
            cmd += ["-f", "s16le", "-ar", str(self.rate), "-ac", str(self.channels),
                    "-i", f"tcp://127.0.0.1:{self.feed.port}?recv_buffer_size=32768"]
        cmd += ["-map", "0:v"]
        if self.feed:
            cmd += ["-map", "1:a"]
        cmd += ["-c:v", "libx264", "-preset", self.preset, "-tune", "zerolatency",
                "-pix_fmt", "yuv420p", "-b:v", self.bitrate, "-maxrate", self.bitrate,
                "-bufsize", _double_bitrate(self.bitrate),
                "-g", str(self.gop), "-sc_threshold", "0"]
        if self.feed:
            cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", str(self.rate)]

        # 主编码器只往本地 relay 吐 FLV：推流、录制都是各自独立的订阅进程，开关互不影响
        try:
            self.relay = FlvRelay()
        except Exception as exc:  # noqa: BLE001
            self.relay = None
            self._log.append(f"推流中继启动失败: {exc}")

        fallback_rec = False
        if self.relay is not None:
            cmd += ["-f", "flv", f"tcp://127.0.0.1:{self.relay.port}"]
        else:                       # relay 起不来时退回老做法：直接录 TS，保证有节目留下
            stamp = time.strftime("%Y%m%d_%H%M%S")
            self.ts_path = os.path.abspath(os.path.join(self.record_dir, f"PROGRAM_{stamp}.ts"))
            self.mp4_path = os.path.splitext(self.ts_path)[0] + ".mp4"
            cmd += ["-f", "mpegts", self.ts_path.replace("\\", "/")]
            fallback_rec = True

        self.cmd = cmd
        self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                                      bufsize=0)
        self.state = "running"
        self.recording = fallback_rec
        self.started_at = time.time() if fallback_rec else 0.0
        self._stop.clear()
        self._thread = threading.Thread(target=self._writer, name="pgm-writer", daemon=True)
        self._thread.start()
        self._reader = threading.Thread(target=self._drain, name="pgm-log", daemon=True)
        self._reader.start()
        for i in range(3):          # 恢复上次开着的推流
            if self.push_on[i] and self.rtmps[i]:
                self._start_push(i)
        return True

    # ---------------- 录制（独立订阅 relay，不影响推流） ----------------
    def start_record(self):
        if self.recording:
            return True
        if self._proc is None or self._proc.poll() is not None:
            self.start()
        if self.relay is None:
            return False
        os.makedirs(self.record_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        # 直接落 FLV：与主编码器出来的流同格式，-c copy 不需要任何 bitstream filter，
        # 停录后再无损转 MP4（ffmpeg 转封装会自动补 ADTS/avcC）
        self.rec_path = os.path.abspath(os.path.join(self.record_dir, f"PROGRAM_{stamp}.flv"))
        self.ts_path = self.rec_path
        self.mp4_path = os.path.splitext(self.rec_path)[0] + ".mp4"
        self.rec_sub = self.relay.add(
            "recording:" + os.path.basename(self.rec_path),
            out_args=["-c", "copy", "-f", "flv", self.rec_path.replace("\\", "/")])
        self.recording = True
        self.started_at = time.time()
        return True

    def stop_record(self):
        """只停录制，编码器与推流照常跑。返回转好的 mp4 路径。"""
        if not self.recording:
            return ""
        sub, self.rec_sub = self.rec_sub, None
        if sub is not None and self.relay is not None:
            self.relay.remove(sub)
        self.recording = False
        time.sleep(0.6)             # 等这一路 ffmpeg 收尾写完
        return self._remux()

    def _drain(self):
        try:
            for line in self._proc.stderr:
                txt = line.decode("utf-8", "ignore").strip()
                if txt:
                    self._log.append(txt)
        except Exception:
            pass

    def _writer(self):
        while not self._stop.is_set():
            try:
                data = self._vq.get(timeout=0.3)
            except Exception:
                continue
            if data is None:
                break
            try:
                self._proc.stdin.write(data)
            except Exception as exc:  # noqa: BLE001
                self._log.append(f"写管道失败: {exc}")
                self.state = "error"
                break
        try:
            self._proc.stdin.flush()
            self._proc.stdin.close()
        except Exception:
            pass

    # ---------------- 数据写入 ----------------
    def write_video(self, frame):
        self.frames += 1
        try:
            self._vq.put_nowait(frame.tobytes())
        except Exception:
            self.dropped += 1
            try:
                self._vq.get_nowait()
                self._vq.put_nowait(frame.tobytes())
            except Exception:
                pass

    def write_audio(self, pcm: bytes):
        if self.feed is not None:
            self.feed.write(pcm)

    # ---------------- 停机 ----------------
    def stop(self):
        path = ""
        try:
            path = self.stop_record()
        except Exception:
            pass
        self._stop.set()
        for i in range(3):
            self._stop_push(i)
        if self.relay is not None:
            self.relay.stop()
            self.relay = None
        try:
            self._vq.put_nowait(None)
        except Exception:
            pass
        if self._thread is not None:
            self._thread.join(timeout=3)   # 先让写线程退出，避免与 close 抢 stdin
            self._thread = None
        if self.feed is not None:
            self.feed.stop()               # 音频源 EOF，否则编码器可能卡在音频输入
            self.feed = None
        if self._proc is not None:
            try:
                self._proc.stdin and self._proc.stdin.close()
            except Exception:
                pass
            try:
                self._proc.wait(6)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                try:
                    self._proc.wait(2)
                except Exception:
                    pass
            self._proc = None
        self.recording = False
        self.state = "stopped"
        return path or self._remux()

    def _remux(self):
        """TS -> MP4（-c copy），失败则保留 TS。"""
        if not self.ts_path or not os.path.exists(self.ts_path):
            return ""
        if os.path.getsize(self.ts_path) < 50_000:
            return ""
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
               "-i", self.ts_path, "-c", "copy", "-movflags", "+faststart", self.mp4_path]
        try:
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=300)
            if r.returncode == 0 and os.path.exists(self.mp4_path):
                try:
                    os.remove(self.ts_path)
                except OSError:
                    pass
                return self.mp4_path
        except Exception:
            pass
        return self.ts_path

    # ---------------- 状态 ----------------
    def set_rtmp(self, url, index=0):
        """设置第 index 路推流地址（0~2），返回当前三路地址。"""
        try:
            i = int(index)
        except (TypeError, ValueError):
            i = 0
        if not (0 <= i < 3):
            i = 0
        self.rtmps[i] = (url or "").strip()
        self.rtmp = self.rtmps[0]
        if self._push_subs[i] is not None:      # 正在推这一路，换地址要重连
            self._start_push(i)
        return list(self.rtmps)

    # ---------------- 推流开关 ----------------
    def _stop_push(self, i):
        sub = self._push_subs[i]
        self._push_subs[i] = None
        if sub is not None and self.relay is not None:
            self.relay.remove(sub)

    def _start_push(self, i):
        self._stop_push(i)
        if self.relay is None or not self.rtmps[i]:
            return
        self._push_subs[i] = self.relay.add(self.rtmps[i],
                                            out_args=_push_args(self.rtmps[i]))

    def set_push(self, index, on):
        try:
            i = int(index)
        except (TypeError, ValueError):
            i = 0
        if not (0 <= i < 3):
            i = 0
        self.push_on[i] = bool(on)
        if on:
            self._start_push(i)
        else:
            self._stop_push(i)
        return {"index": i, "on": bool(on), "pushes": self.push_status()}

    def push_status(self):
        out = []
        for i in range(3):
            sub = self._push_subs[i]
            if sub is not None and self.relay is not None:
                info = self.relay.info(sub)
                info["on"] = True
            else:
                info = {"url": self.rtmps[i], "alive": False, "dropped": 0,
                        "queued": 0, "on": False}
            out.append(info)
        return out

    def status(self):
        alive = self._proc is not None and self._proc.poll() is None
        fname = os.path.basename(self.mp4_path) if self.mp4_path else ""
        # 文件已被删除（如回放面板删掉当前这段）就别再显示成"正在录这个文件"
        if fname and not self.recording and not os.path.exists(self.mp4_path):
            fname = ""
        return {
            "state": self.state if alive or self.state == "stopped" else "error",
            "recording": self.recording,
            "file": fname,
            "elapsed": int(time.time() - self.started_at) if self.recording else 0,
            "frames": self.frames,
            "dropped": self.dropped,
            "rtmp": self.rtmp,
            "rtmps": list(self.rtmps),
            "push_on": list(self.push_on),
            "pushes": self.push_status(),
            "audio": self.audio_enabled and self.feed is not None,
            "last_error": self._log[-1] if self._log else "",
            "rec_log": list(self.rec_sub["log"]) if self.rec_sub else [],
        }