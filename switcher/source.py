"""输入源采集层（8 路混合信号）。

每路信号由独立 FFmpeg 进程解码为固定分辨率 rawvideo(BGR24) 与 PCM(s16le)，
Python 侧只做"取最新帧 + 混音"；单路挂线、拔线、断流都会自动重连，不影响整体出图。

支持的 input_type
  v4l2    SDI/HDMI 采集卡 /dev/videoN（本项目 4 路 SDI 走这里）
  file    本地视频文件播放（VTR，支持 播放/暂停/定位/重播）
  rtsp / rtmp / http / srt   网络信号（拉流）
  dshow   Windows 采集设备
  ndi     NDI 源（ffmpeg 需带 libndi_newtek）
  lavfi   内置测试信号（无卡自检）
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
from collections import deque

import numpy as np

FFMPEG = os.environ.get("FFMPEG_BIN") or shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = os.environ.get("FFPROBE_BIN") or shutil.which("ffprobe") or "ffprobe"

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
NETWORK_TYPES = ("rtsp", "rtmp", "http", "https", "srt", "udp", "network")


def _popen(stdout=subprocess.PIPE):
    kw = dict(stdout=stdout, stderr=subprocess.DEVNULL, bufsize=0, stdin=subprocess.DEVNULL)
    if os.name == "nt":
        kw["creationflags"] = _CREATE_NO_WINDOW
    return kw


def _read_exact(stream, n):
    """管道读满 n 字节；EOF 或管道关闭返回 None。"""
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        try:
            k = stream.readinto(view[got:])
        except (ValueError, OSError):
            return None
        if not k:
            return None
        got += k
    return buf


def _terminate(proc):
    """结束解码进程。刻意不关闭 stdout：由读线程自己收到 EOF 后关闭，
    避免跨线程 close 一个正在 readinto 的管道导致卡死。"""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGCONT)  # 别把暂停的进程杀不掉
            except Exception:
                pass
            proc.terminate()
            try:
                proc.wait(2)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:
        pass


def probe_duration(path):
    if not path or not os.path.exists(path):
        return 0.0
    try:
        r = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, text=True, timeout=15)
        return float((r.stdout or "0").strip() or 0)
    except Exception:
        return 0.0


class VideoSource:
    """单路视频采集 / 播放。线程内持有一个 FFmpeg 解码进程，异常自动重启。"""

    def __init__(self, cfg, width, height, fps):
        self.cfg = cfg
        self.id = cfg.get("id", "CAM")
        self.name = cfg.get("name", self.id)
        self.group = cfg.get("group", "")
        self.w = width
        self.h = height
        self.fps = fps
        self.kind = (cfg.get("input_type") or "v4l2").lower()
        self.is_file = self.kind == "file"

        self._lock = threading.Lock()
        self._frame = None
        self._ts = 0.0
        self._count = 0
        self._stamps = deque(maxlen=40)

        self._stop = threading.Event()
        self._thread = None
        self._proc = None
        self._audio = None

        self.state = "idle"
        self.error = ""
        self.reconnects = 0
        self.cmd = ""

        # VTR 控制
        self.paused = False
        self.seek_req = None
        self.base_offset = float(cfg.get("start", 0) or 0)
        self._pos_frames = 0
        # 文件源启动后停在第一帧待机（standby），切到 PGM 才从头播；
        # cue_mode 表示"还差一帧首帧没读到"，读到后自动转 paused。
        self.standby = self.is_file
        self.cue_mode = self.is_file
        self.duration = probe_duration(cfg.get("input", "")) if self.is_file else 0.0
        self._next_t = 0.0
        # 选中片源后先把文件读进内存盘（/dev/shm），起播不用等磁盘
        self.cache_path = ""
        self._cache_job = None
        self._mem_ok = os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK)
        if self.is_file:
            self._start_precache()

    # ---------------- 内存预载 ----------------
    def _start_precache(self, path=None):
        """把选中片源拷进内存盘（/dev/shm），之后解码全从内存读，起播不用等磁盘。"""
        src = os.path.abspath(path or self.cfg.get("input") or "")
        if not self.is_file or not src or not os.path.isfile(src) or not self._mem_ok:
            return False
        try:
            size = os.path.getsize(src)
            stv = os.statvfs("/dev/shm")
            free = stv.f_bavail * stv.f_frsize
        except Exception:
            return False
        # 太大的片子会挤爆内存，超过 1.5G 或内存盘放不下就不预载
        if size <= 0 or size > 1_500_000_000 or free < size * 1.15 + 64 * 1024 * 1024:
            self.cache_path = ""
            return False
        ext = os.path.splitext(src)[1] or ".mp4"
        dest = f"/dev/shm/switcher_{self.id}.cache{ext}"
        for old in os.listdir("/dev/shm"):
            if old.startswith(f"switcher_{self.id}.cache"):
                try:
                    os.remove(os.path.join("/dev/shm", old))
                except Exception:
                    pass
        self.cache_path = ""

        def job():
            tmp = dest + ".part"
            try:
                shutil.copyfile(src, tmp)
                if os.path.getsize(tmp) != size:
                    raise IOError("大小不一致")
                os.replace(tmp, dest)
                self.cache_path = dest
                print(f"[{self.id}] 片源已预载进内存 {os.path.basename(src)} "
                      f"{size / 1048576:.0f}MB")
            except Exception as exc:  # noqa: BLE001
                print(f"[{self.id}] 预载失败: {exc}")
                try:
                    os.remove(tmp)
                except Exception:
                    pass

        self._cache_job = threading.Thread(target=job, name=f"cache-{self.id}", daemon=True)
        self._cache_job.start()
        return True

    def _play_path(self):
        """解码时用哪个路径：内存里有一份就用内存里的。"""
        c = self.cache_path
        if c and os.path.isfile(c):
            try:
                if os.path.getsize(c) == os.path.getsize(os.path.abspath(self.cfg.get("input") or "")):
                    return c
            except OSError:
                pass
        return self.cfg.get("input")

    # ---------------- 生命周期 ----------------
    def start(self):
        if not self.cfg.get("enabled", True):
            self.state = "disabled"
            return
        self._thread = threading.Thread(target=self._loop, name=f"src-{self.id}", daemon=True)
        self._thread.start()
        if self.cfg.get("audio_device") or self.cfg.get("audio_input") or (
                self.is_file and self.cfg.get("audio", True)) or (
                self.kind in NETWORK_TYPES and self.cfg.get("audio", True)):
            self._audio = AudioSource(self.cfg, audio_only_args(self.cfg), self.id)
            self._audio.start()
            if self.is_file:
                self._audio.stop_now()      # 视频待机，声音也先不出
            else:
                self._audio.play(0.0)       # 采集卡 / 网络流音频常开

    def stop(self):
        self._stop.set()
        _terminate(self._proc)
        if self._audio:
            self._audio.stop()
        if self._thread:
            self._thread.join(timeout=3)
        try:                          # 顺手把内存盘里的预载清掉
            if self.cache_path and os.path.isfile(self.cache_path):
                os.remove(self.cache_path)
        except Exception:
            pass
        self.cache_path = ""

    def reconnect(self):
        """强制重启本路解码进程（现场换线、拔插后再连）。"""
        _terminate(self._proc)
        self.state = "starting"

    def set_input(self, url=None, kind=None):
        """运行中改地址（网络流换源）：改配置后重启本路 ffmpeg，无需重启整个服务。"""
        if self.is_file:
            return False
        new_cfg = dict(self.cfg)
        if url:
            new_cfg["input"] = url.strip()
        if kind:
            new_cfg["input_type"] = kind.strip().lower()
            self.kind = new_cfg["input_type"]
            if self.kind not in NETWORK_TYPES:
                return False
        self.cfg = new_cfg          # 整体替换，读方各自持有引用，天然原子
        self.reconnects = 0
        self.error = ""
        # 音频是独立 ffmpeg，地址变了要一并重建
        if self._audio:
            try:
                self._audio.stop()
            except Exception:
                pass
            self._audio = AudioSource(new_cfg, audio_only_args(new_cfg), self.id)
            self._audio.start()
        _terminate(self._proc)
        self.state = "starting"
        return True

    # ---------------- VTR 控制 ----------------
    def pause(self):
        if not self.is_file:
            return False
        with self._lock:
            self.paused = True
        if self._audio:
            self._audio.pause()      # 声音一起停，别出现"画面停了声音还在走"
        return True

    def resume(self):
        if not self.is_file:
            return False
        with self._lock:
            self.paused = False
            self.standby = False
            self.cue_mode = False
            self._next_t = 0.0
        if self._audio:
            self._audio.resume()
        if self._proc and os.name != "nt":
            try:
                self._proc.send_signal(signal.SIGCONT)
            except Exception:
                pass
        return True

    def play_from_start(self):
        """从第一帧起播（待机片切上 PGM 时调用）。

        解码进程还活着就停在首帧，直接把暂停标志放掉，画面瞬间出来；
        只有进程没了（异常退出、刚换片）才重新拉进程。
        """
        if not self.is_file:
            return False
        proc = self._proc
        alive = proc is not None and proc.poll() is None
        was_standby = bool(self.standby)
        with self._lock:
            self.paused = False
            self.standby = False
            self.cue_mode = False
            self._pos_frames = 0
            self._next_t = 0.0
        if alive and was_standby:
            self.state = "live"
            if self._audio:
                self._audio.play(0.0)
            return True
        self.seek_req = 0.0
        if self._audio:
            self._audio.play(0.0)
        _terminate(self._proc)       # 进程已死：重启解码，-ss 0，保证从首帧开始
        self.state = "starting"
        return True

    def _to_standby(self):
        """回到待机：停在第一帧，声音停。"""
        with self._lock:
            self.paused = True
            self.standby = True
            self.cue_mode = True
            self._pos_frames = 0
            self._next_t = 0.0
        self.seek_req = 0.0
        if self._audio:
            self._audio.stop_now()
        _terminate(self._proc)

    def seek(self, seconds):
        """定位：重启解码进程并从头 -ss 切入。"""
        if not self.is_file:
            return False
        with self._lock:
            self.paused = False
            self.standby = False
            self.cue_mode = False
            self._next_t = 0.0
        self.seek_req = max(0.0, float(seconds))
        if self._audio:
            self._audio.play(self.seek_req)
        _terminate(self._proc)
        return True

    def restart(self):
        return self.seek(0.0)

    def stop_standby(self):
        """停止播放，回到第一帧待机（画面停在首帧，声音停）。"""
        if not self.is_file:
            return False
        if getattr(self, "standby", False):
            return True
        self._to_standby()
        return True

    def set_file(self, path):
        """换一份片源（上传的新视频），立刻解出首帧待机，音频一并重建。"""
        if not self.is_file or not path:
            return False
        new_cfg = dict(self.cfg)
        new_cfg["input"] = path
        self.cfg = new_cfg
        self.duration = probe_duration(path)
        self.base_offset = 0.0
        with self._lock:
            self.paused = True
            self.standby = True
            self.cue_mode = True
            self._next_t = 0.0
            self._pos_frames = 0
            self._frame = None          # 先清掉上一部片子的旧画面，别让它冒充首帧
            self._ts = 0.0
        if self._audio:
            try:
                self._audio.stop()
            except Exception:
                pass
            self._audio = AudioSource(new_cfg, audio_only_args(new_cfg), self.id)
            self._audio.start()
            self._audio.stop_now()      # 换片后同样先待机在首帧
        self._start_precache(path)      # 读进内存，切上 PGM 更快
        self.seek_req = 0.0       # 让 _loop 立刻按新文件重启，不计入重连
        _terminate(self._proc)
        self.state = "starting"
        self.error = ""
        return True

    # ---------------- 状态 ----------------
    def get_frame(self):
        with self._lock:
            return self._frame, (time.monotonic() - self._ts) if self._ts else 999.0

    @property
    def age(self):
        with self._lock:
            return (time.monotonic() - self._ts) if self._ts else 999.0

    @property
    def measured_fps(self):
        with self._lock:
            st = list(self._stamps)
        if len(st) < 2:
            return 0.0
        span = st[-1] - st[0]
        return (len(st) - 1) / span if span > 0 else 0.0

    @property
    def position(self):
        if not self.is_file:
            return 0.0
        pos = self.base_offset + self._pos_frames / float(self.fps)
        if self.cfg.get("loop", False) and self.duration > 0:
            pos = pos % self.duration
        return pos

    def status(self):
        age = self.age
        st = self.state
        if st == "live" and age > 2.0 and not self.paused:
            st = "stalled"
        if self.paused:
            st = "paused"
        return {
            "id": self.id,
            "name": self.name,
            "group": self.group,
            "kind": self.kind,
            "state": st,
            "fps": round(self.measured_fps, 1),
            "reconnects": self.reconnects,
            "age": round(min(age, 99.0), 2),
            "error": self.error,
            "device": self.cfg.get("device") or self.cfg.get("input") or "",
            "duration": round(self.duration, 1),
            "position": round(min(self.position, self.duration) if self.duration else self.position, 1),
            "paused": self.paused,
            "standby": self.standby,
            "cached": bool(self.cache_path and os.path.isfile(self.cache_path)),
        }

    def pop_audio(self, samples):
        if self._audio is None:
            return None
        return self._audio.pop(samples)

    # ---------------- 内部 ----------------
    def _loop(self):
        backoff = 0.5
        frame_bytes = self.w * self.h * 3
        while not self._stop.is_set():
            if self.seek_req is not None:
                self.base_offset = self.seek_req
                self.seek_req = None
            cmd = self._build_cmd()
            self.cmd = " ".join(cmd)
            try:
                proc = subprocess.Popen(cmd, **_popen())
            except FileNotFoundError:
                self.state = "error"
                self.error = f"找不到 ffmpeg: {FFMPEG}"
                if self._stop.wait(3):
                    break
                continue
            except Exception as exc:  # noqa: BLE001
                self.state = "error"
                self.error = str(exc)
                if self._stop.wait(2):
                    break
                continue

            self._proc = proc
            self.state = "starting"
            self._pos_frames = 0
            self._next_t = 0.0
            # 待机的片源重启解码后，仍然要先取一帧首帧再停住
            if self.is_file and self.standby:
                self.cue_mode = True
            first = False
            while not self._stop.is_set():
                # 有新的定位/换片请求：先别读这个旧进程，交给外层重启，避免把旧片画面当首帧
                if self.seek_req is not None:
                    break
                # 暂停时不读管道：管道写满后 ffmpeg 自然阻塞，播放器停在当前帧
                # cue_mode 是例外——还差一帧首帧没拿到，要读完这一帧再停
                if self.paused and not self.cue_mode:
                    time.sleep(0.02)
                    continue
                buf = _read_exact(proc.stdout, frame_bytes)
                if buf is None:
                    break
                arr = np.frombuffer(buf, dtype=np.uint8).reshape(self.h, self.w, 3)
                now = time.monotonic()
                with self._lock:
                    self._frame = arr
                    self._ts = now
                    self._count += 1
                    self._pos_frames += 1
                    self._stamps.append(now)
                if not first:
                    first = True
                    self.state = "live"
                    self.error = ""
                    backoff = 0.5
                if self.cue_mode:        # 首帧到手，转入待机
                    with self._lock:
                        self.paused = True
                        self.standby = True
                        self.cue_mode = False
                    continue

                # 文件播放按帧率配速：管道回压让 ffmpeg 跟着实时出帧，
                # 否则 -stream_loop 会在循环点突发读满，播放速度失控。
                if self.is_file and not self.paused:
                    if self._next_t == 0.0:
                        self._next_t = now
                    self._next_t += 1.0 / self.fps
                    d = self._next_t - time.monotonic()
                    if d > 0:
                        time.sleep(d)
                    elif d < -1.0:
                        self._next_t = time.monotonic()

            _terminate(proc)
            try:
                proc.stdout.close()
            except Exception:
                pass
            self._proc = None
            # 定位请求导致的退出：立刻重启，不计入重连
            if self.seek_req is not None:
                continue
            if self._stop.is_set():
                break
            if self.is_file:
                # 片子播完：回到第一帧待机，等下一次切上 PGM
                self._to_standby()
                continue
            self.state = "stalled" if first else "error"
            self.reconnects += 1
            if self._stop.wait(backoff):
                break
            backoff = min(backoff * 1.7, 5.0)

    def _build_cmd(self):
        c = self.cfg
        t = self.kind
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]

        if t == "v4l2":
            cmd += ["-thread_queue_size", "512", "-f", "v4l2"]
            if c.get("input_format"):
                cmd += ["-input_format", str(c["input_format"])]
            if c.get("size"):
                cmd += ["-video_size", str(c["size"])]
            if c.get("framerate"):
                cmd += ["-framerate", str(c["framerate"])]
            cmd += ["-i", c["device"]]

        elif t == "dshow":
            cmd += ["-thread_queue_size", "512", "-f", "dshow"]
            if c.get("size"):
                cmd += ["-video_size", str(c["size"])]
            if c.get("framerate"):
                cmd += ["-framerate", str(c["framerate"])]
            spec = f'video={c["device"]}'
            if c.get("audio_device"):
                spec += f':audio={c["audio_device"]}'
            cmd += ["-i", spec]

        elif t == "file":
            if self.base_offset > 0:
                cmd += ["-ss", f"{self.base_offset:.3f}"]
            cmd += ["-re"]
            if c.get("loop", False):
                cmd += ["-stream_loop", "-1"]
            cmd += ["-i", self._play_path()]

        elif t in NETWORK_TYPES:
            if t == "rtsp":
                cmd += ["-rtsp_transport", c.get("transport", "tcp")]
            cmd += ["-fflags", "nobuffer", "-flags", "low_delay",
                    "-thread_queue_size", "512", "-i", c["input"]]

        elif t == "ndi":
            cmd += ["-f", "libndi_newtek", "-i", c["input"]]

        elif t in ("lavfi", "test"):
            cmd += ["-re", "-f", "lavfi", "-i", c["input"]]

        else:
            cmd += ["-re", "-i", c["input"]]

        vf = (
            f"fps={self.fps},"
            f"scale={self.w}:{self.h}:force_original_aspect_ratio=decrease,"
            f"pad={self.w}:{self.h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        )
        if c.get("deinterlace"):
            vf = "yadif," + vf
        cmd += ["-an", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        return cmd


class AudioSource:
    """单路音频采集，每块 40ms 与一帧画面（25fps）严格对齐，供合成循环逐帧取用。"""

    BLOCK_MS = 40

    def __init__(self, cfg, input_args, sid):
        self.cfg = cfg
        self.id = sid
        self.input_args = input_args
        self.rate = 48000
        self._stop = threading.Event()
        self._thread = None
        self._proc = None
        self._q = None
        self._run = threading.Event()     # 置位才真正解码；清位=待机不出声
        self._offset = 0.0                # 下次起播的起始秒数（配合视频定位）
        self.paused = False

    def start(self):
        if not self.input_args:
            return
        self._thread = threading.Thread(target=self._loop, name=f"aud-{self.id}", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        _terminate(self._proc)

    def _flush(self):
        if self._q is not None:
            while True:
                try:
                    self._q.get_nowait()
                except Exception:  # noqa: BLE001
                    break

    # ---- VTR 配套控制 ----
    def play(self, offset=0.0):
        """从 offset 秒开始播（重新拉起 ffmpeg）。"""
        self._offset = max(0.0, float(offset or 0))
        self.paused = False
        self._run.set()
        self._flush()
        _terminate(self._proc)

    def stop_now(self):
        """转待机：停解码、清队列，不出声。"""
        self._run.clear()
        self.paused = False
        self._offset = 0.0
        self._flush()
        _terminate(self._proc)

    def pause(self):
        """暂停但保留位置（SIGSTOP 进程）。"""
        self.paused = True
        self._flush()
        p = self._proc
        if p is not None and p.poll() is None:
            try:
                p.send_signal(signal.SIGSTOP)
            except Exception:  # noqa: BLE001
                pass

    def resume(self):
        if not self._run.is_set():
            self.play(self._offset)
            return
        self.paused = False
        p = self._proc
        if p is not None and p.poll() is None:
            try:
                p.send_signal(signal.SIGCONT)
            except Exception:  # noqa: BLE001
                pass

    def flush(self):
        """清空已采到但还没播出的音频（切换信号时用，避免播出上一路的声音）。"""
        self._flush()

    def pop(self, samples):
        """取一块音频，长度固定为 samples 个采样（左右声道各一份）。

        顺序取用，不做频繁切片——切片会让声音一卡一卡的。
        只有积压超过 8 块（约 0.3 秒）时才一次性追平，平时绝不丢块。
        """
        if self._q is None or self.paused or not self._run.is_set():
            return None
        try:
            if self._q.qsize() > 6:            # 积压超过 0.24 秒：一次性丢掉多余的，只留 2 块
                while self._q.qsize() > 2:
                    self._q.get_nowait()
        except Exception:  # noqa: BLE001
            pass
        try:
            data = self._q.get_nowait()
        except Exception:
            return None
        arr = np.frombuffer(data, dtype=np.int16)
        need = int(samples) * 2
        if arr.size == need:
            return arr
        if arr.size > need:                     # 块比要的长：截断
            return arr[:need].copy()
        out = np.zeros(need, dtype=np.int16)    # 块短：补静音，保证输出长度恒定
        out[:arr.size] = arr
        return out

    def _loop(self):
        import queue as _q

        block_bytes = int(self.rate * 2 * 2 * self.BLOCK_MS / 1000)
        self._q = _q.Queue(maxsize=8)
        backoff = 0.5
        while not self._stop.is_set():
            if not self._run.is_set():        # 待机：不拉进程，等起播命令
                self._stop.wait(0.1)
                continue
            args = list(self.input_args)
            if self._offset > 0 and "-i" in args:
                i = args.index("-i")
                args = args[:i] + ["-ss", f"{self._offset:.3f}"] + args[i:]
            cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]
            cmd += args
            cmd += ["-vn", "-ac", "2", "-ar", str(self.rate), "-f", "s16le", "-"]
            try:
                proc = subprocess.Popen(cmd, **_popen())
            except Exception:  # noqa: BLE001
                if self._stop.wait(2):
                    break
                continue
            self._proc = proc
            ok = False
            while not self._stop.is_set():
                if not self._run.is_set():
                    break
                buf = _read_exact(proc.stdout, block_bytes)
                if buf is None:
                    break
                ok = True
                try:
                    self._q.put_nowait(bytes(buf))
                except Exception:
                    try:
                        self._q.get_nowait()
                        self._q.put_nowait(bytes(buf))
                    except Exception:
                        pass
            _terminate(proc)
            self._proc = None
            if self._stop.is_set():
                break
            if not self._run.is_set():
                continue
            if self._stop.wait(backoff):
                break
            backoff = 2.0 if ok else min(backoff * 1.6, 5.0)


def audio_only_args(cfg):
    """构造单路音频输入参数（采集卡 ALSA / 文件 / 网络流 / 测试音）。"""
    t = (cfg.get("audio_input_type") or "").lower()
    if not t:
        if cfg.get("audio_device"):
            t = "alsa"
        elif cfg.get("audio_input"):
            t = "lavfi" if cfg.get("input_type") in ("lavfi", "test") else "stream"
        elif cfg.get("input_type") == "file":
            return ["-re", "-i", cfg["input"]]
        elif (cfg.get("input_type") or "").lower() in NETWORK_TYPES:
            return ["-thread_queue_size", "512", "-i", cfg["input"]]
        else:
            return ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]

    if t == "alsa":
        return ["-thread_queue_size", "512", "-f", "alsa", "-i", cfg["audio_device"]]
    if t == "dshow":
        return ["-f", "dshow", "-i", f'audio={cfg["audio_device"]}']
    if t == "lavfi":
        return ["-re", "-f", "lavfi", "-i", cfg["audio_input"]]
    if t == "silence":
        return ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    if t == "file":
        return ["-re", "-i", cfg.get("audio_input") or cfg["input"]]
    return ["-thread_queue_size", "512", "-i", cfg.get("audio_input") or cfg.get("input")]