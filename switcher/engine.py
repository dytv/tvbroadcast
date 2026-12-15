"""切换引擎：把四路输入按导播指令合成成一路 PGM。

线程模型
  · 每个输入源：解码线程（source.py）
  · 主合成线程：按 fps 定时出帧 —— 选源 / 转场 / 淡黑 / 键控包装 -> 编码器
  · 音频线程：20ms 一块混音，跟随 PGM 做交叉淡化
  · Web 线程：只读快照 + 下发指令，不阻塞出帧
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import time
import threading

import numpy as np

from .output import ProgramOutput
from .overlay import Graphics
from .source import VideoSource

BLACK_FRAME_CACHE = {}

# 九个可独立设字色/字号/字体的字幕槽位（锚点固定，位置靠 dx/dy 微调）
LAYER_SLOTS = [
    ("TL", "左上角", "TL"),
    ("TR", "右上角", "TR"),
    ("BL", "左下角", "BL"),
    ("BR", "右下角", "BR"),
    ("MC", "中下", "MC"),
    ("MT", "中上", "MT"),
    ("FS1", "全屏 1", "FS1"),
    ("FS2", "全屏 2", "FS2"),
    ("LOGO", "台标", "TR"),
]


class AudioFilePlayer:
    """本地音频文件播放：ffmpeg 解码成 48k 立体声 s16le，由音频线程按需拉取。"""

    def __init__(self, rate=48000):
        self.rate = rate
        self.path = ""
        self.playing = False
        self.loop = True
        self.dur = 0.0
        self.pos = 0.0
        self.proc = None
        self._lock = threading.Lock()

    # ---------- 内部 ----------
    def _spawn(self):
        try:
            self.proc = subprocess.Popen(
                ["ffmpeg", "-v", "quiet", "-nostdin", "-re", "-i", self.path,
                 "-f", "s16le", "-ar", str(self.rate), "-ac", "2", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        except Exception as exc:  # noqa: BLE001
            print("[audio] 打开文件失败:", exc)
            self.proc = None
            self.playing = False

    def _kill(self):
        p, self.proc = self.proc, None
        if p:
            try:
                p.kill()
                p.wait(timeout=2)
            except Exception:  # noqa: BLE001
                pass

    def _probe(self):
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                 "-of", "csv=p=0", self.path],
                capture_output=True, timeout=8).stdout.decode().strip()
            return float(out) if out else 0.0
        except Exception:  # noqa: BLE001
            return 0.0

    # ---------- 对外 ----------
    def load(self, path):
        with self._lock:
            self._kill()
            self.playing = False
            self.path = path or ""
            self.pos = 0.0
            self.dur = self._probe() if (self.path and os.path.isfile(self.path)) else 0.0
            return {"ok": bool(self.path and os.path.isfile(self.path)),
                    "dur": round(self.dur, 1)}

    def play(self, loop=None):
        with self._lock:
            if loop is not None:
                self.loop = bool(loop)
            if not self.path or not os.path.isfile(self.path):
                return False
            self._kill()
            self.pos = 0.0
            self._spawn()
            self.playing = self.proc is not None
            return self.playing

    def stop(self):
        with self._lock:
            self.playing = False
            self.pos = 0.0
            self._kill()
        return True

    def read(self, nbytes):
        """拉一段 PCM；不足补静音，保证长度恒定。"""
        nbytes = int(nbytes)
        with self._lock:
            if not self.playing or self.proc is None:
                return None
            buf = b""
            guard = 0
            while len(buf) < nbytes and guard < 4:
                chunk = self.proc.stdout.read(nbytes - len(buf))
                if not chunk:
                    guard += 1
                    if self.loop:
                        self._kill()
                        self._spawn()
                        self.pos = 0.0
                        if self.proc is None:
                            self.playing = False
                            break
                        continue
                    self.playing = False
                    self._kill()
                    break
                buf += chunk
            if not buf:
                return None
            self.pos += len(buf) / (4.0 * self.rate)
            if len(buf) < nbytes:
                buf += b"\x00" * (nbytes - len(buf))
            return buf

    def status(self):
        return {"path": self.path, "playing": self.playing, "loop": self.loop,
                "dur": round(self.dur, 1), "pos": round(self.pos, 1),
                "name": os.path.basename(self.path) if self.path else ""}


def list_capture_devices():
    """列出本机可采集的声卡（arecord -l），USB 声卡排在前面。"""
    out = []
    try:
        txt = subprocess.run(["arecord", "-l"], capture_output=True, timeout=6) \
            .stdout.decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return out
    for line in txt.splitlines():
        m = re.match(r"\s*card\s+(\d+):\s+(\S+)\s*\[([^\]]*)\],\s*device\s+(\d+):\s*([^\[]*)",
                     line)
        if not m:
            continue
        card, cid, cname, dev, dname = m.groups()
        out.append({"card": int(card), "device": int(dev), "id": cid.strip(),
                    "name": cname.strip() or dname.strip(),
                    "dev": "plughw:%s,%s" % (card, dev),
                    "usb": ("usb" in (cid + cname).lower())})
    out.sort(key=lambda d: (not d["usb"], d["card"], d["device"]))
    return out


def pick_capture_device(devs=None):
    """优先 USB 声卡，其次排除采集卡后的第一张，最后兜底第一张。"""
    devs = list_capture_devices() if devs is None else devs
    if not devs:
        return ""
    for d in devs:
        if d["usb"]:
            return d["dev"]
    for d in devs:
        if "pl330b" not in d["id"].lower():
            return d["dev"]
    return devs[0]["dev"]


class AudioLineIn:
    """USB 声卡 / 现场调音台输入：ffmpeg 采 ALSA，后台线程缓存 PCM 供混音线程拉取。"""

    def __init__(self, rate=48000):
        self.rate = rate
        self.device = ""
        self.alive = False
        self.err = ""
        self.proc = None
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thr = None

    def set_device(self, dev):
        self.stop()
        self.device = (dev or "").strip()
        if self.device:
            self._stop.clear()
            self._thr = threading.Thread(target=self._run, name="linein", daemon=True)
            self._thr.start()
        return self.device

    def _run(self):
        cmd = ["ffmpeg", "-v", "quiet", "-nostdin", "-f", "alsa", "-i", self.device,
               "-f", "s16le", "-ar", str(self.rate), "-ac", "2", "-"]
        cap = self.rate * 4          # 最多缓存 1 秒，防止延迟越积越大
        while not self._stop.is_set():
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL, bufsize=0)
                self.alive = True
                self.err = ""
                while not self._stop.is_set():
                    chunk = self.proc.stdout.read(8192)
                    if not chunk:
                        break
                    with self._lock:
                        self._buf.extend(chunk)
                        if len(self._buf) > cap:
                            del self._buf[:len(self._buf) - cap]
            except Exception as exc:  # noqa: BLE001
                self.err = str(exc)
            finally:
                self.alive = False
                p, self.proc = self.proc, None
                if p:
                    try:
                        p.kill()
                        p.wait(timeout=2)
                    except Exception:  # noqa: BLE001
                        pass
            if self._stop.is_set():
                break
            time.sleep(1.2)          # 设备没插 / 被占用时别空转
        self.alive = False

    def pop(self, nbytes):
        with self._lock:
            if len(self._buf) < nbytes:
                return None
            data = bytes(self._buf[:nbytes])
            del self._buf[:nbytes]
        return np.frombuffer(data, dtype=np.int16)

    def stop(self):
        self._stop.set()
        t, self._thr = self._thr, None
        if t:
            t.join(timeout=2.5)
        with self._lock:
            self._buf.clear()
        self.alive = False

    def status(self):
        return {"device": self.device, "alive": self.alive, "err": self.err}


def default_layers():
    out = {}
    for key, label, anchor in LAYER_SLOTS:
        out[key] = {
            "label": label,
            "anchor": anchor,
            "on": False,
            "text": "",
            "color": "#ffffff",
            "size": 60 if key.startswith("FS") else (60 if key == "LOGO" else 34),
            "font": "hei",
            "dx": 0,
            "dy": 0,
            "bg": True,
        }
        if key in ("FS1", "FS2", "LOGO"):
            # 全屏 1/2 与台标都走图片：img 为 assets 下的相对路径，默认整幅居中显示
            out[key]["img"] = ""
            out[key]["fit"] = "contain"
    return out


def _black(w, h):
    key = (w, h)
    if key not in BLACK_FRAME_CACHE:
        BLACK_FRAME_CACHE[key] = np.zeros((h, w, 3), dtype=np.uint8)
    return BLACK_FRAME_CACHE[key]


class Switcher:
    def __init__(self, cfg):
        self.cfg = cfg
        v = cfg["video"]
        self.w = int(v["width"])
        self.h = int(v["height"])
        self.fps = int(v["fps"])

        self.sources = [VideoSource(s, self.w, self.h, self.fps) for s in cfg["sources"]]
        self.gfx = Graphics(self.w, self.h, cfg.get("graphics", {}))
        g = cfg.get("graphics", {})
        self.logo_loaded = False
        if g.get("logo", {}).get("enabled"):
            self.logo_loaded = self.gfx.load_logo(self._abs(g["logo"].get("path", "")))

        self.out = ProgramOutput(cfg)

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._vthread = None
        self._athread = None

        n = len(self.sources)
        self.pgm = 0
        self.pvw = 1 if n > 1 else 0
        self.trans = None
        self.trans_type = "mix"
        self.trans_dur = 0.8
        self.ftb = False
        self.ftb_level = 0.0
        self.ftb_target = 0.0

        self.keys = {
            "logo": bool(self.logo_loaded),
            "l3": False,
            "clock": bool(g.get("clock", True)),
        }
        self.l3_title = "八路直播导播系统"
        self.l3_sub = "4×SDI + 2×视频播放 + 2×网络信号"
        self.l3_anim = 0.0

        self.sub_on = False
        self.sub_text = "现在播出：东营海上风电装备产业园"

        # 9 槽位字幕状态：优先用配置文件里的，缺的槽位补默认
        self.layers = default_layers()
        for k, v in (cfg.get("layers") or {}).items():
            if k in self.layers and isinstance(v, dict):
                self.layers[k].update({kk: vv for kk, vv in v.items() if kk in self.layers[k]})

        a = cfg.get("audio", {})
        self.audio_enabled = bool(a.get("enabled", True))
        self.audio_follow = bool(a.get("follow_program", True))
        self.master = float(a.get("master", 0.9))
        self.rate = int(a.get("sample_rate", 48000))
        # 每帧对应的采样数（25fps → 1920），画面与声音按帧 1:1 输出，永不漂移
        self._ablock = max(256, int(round(self.rate / float(self.fps))))
        self._emit_t = 0.0     # 下一帧应该送出的时刻（用于严格 25 帧/秒送帧）
        self._pcm_subs = []    # 控制端低延迟监听的订阅队列
        self._pcm_lock = threading.Lock()
        # 调音台通道：0=USB 声卡(现场调音台)，1..n=各路信号，n+1=本地音频文件
        self.nch = n + 2
        self.gains = [1.0] * self.nch
        trim = a.get("trim") or []
        mute = a.get("mute") or []
        if len(trim) == self.nch - 1:      # 旧配置没有声卡通道，前面补一路
            trim = [1.0] + list(trim)
            mute = [False] + list(mute) if mute else []
        if not mute:
            # 默认只开第一路（声卡 / 现场调音台），其余通道全部静音
            mute = [False] + [True] * (self.nch - 1)
        self.trim = [float(trim[i]) if i < len(trim) else 1.0 for i in range(self.nch)]
        self.mute = [bool(mute[i]) if i < len(mute) else True for i in range(self.nch)]
        self.levels = [0.0] * self.nch
        self.out_levels = [0.0] * self.nch
        self.out_level = 0.0
        self.out_level_l = 0.0
        self.out_level_r = 0.0
        self.afile = AudioFilePlayer(self.rate)
        if a.get("file"):
            p = a["file"] if os.path.isabs(a["file"]) else os.path.join(os.getcwd(), a["file"])
            self.afile.load(p)
        # USB 声卡：配置里有就用，没有就自动挑（优先 USB，其次非采集卡）
        self.linein = AudioLineIn(self.rate)
        self.linein_device = (a.get("usb_device") or "").strip() or pick_capture_device()

        self.pgm_frame = None
        self.pvw_frame = None
        self.started_at = 0.0
        self.ticks = 0
        self.slow_ticks = 0
        self._sys_cache = None
        self._sys_t = 0.0
        self._cpu_last = None

    # ---------------- 启动/停止 ----------------
    def start(self):
        for s in self.sources:
            s.start()
        self.out.start()
        self.started_at = time.time()
        self._stop.clear()
        if self.linein_device:
            self.linein.set_device(self.linein_device)
        self._vthread = threading.Thread(target=self._run, name="engine", daemon=True)
        self._vthread.start()
        if self.audio_enabled:
            self._athread = threading.Thread(target=self._audio_loop, name="audio", daemon=True)
            self._athread.start()

    def stop(self):
        self._stop.set()
        for t in (self._vthread, self._athread):
            if t:
                t.join(timeout=3)
        try:
            self.afile.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.linein.stop()
        except Exception:  # noqa: BLE001
            pass
        for s in self.sources:
            s.stop()
        self.out.stop()

    # ---------------- 导播指令 ----------------
    def set_pvw(self, i):
        if 0 <= i < len(self.sources):
            self.pvw = i

    def cut(self, i):
        if not (0 <= i < len(self.sources)):
            return
        with self._lock:
            self.trans = None
            self.pgm = i
        self._cue_source(i)

    def _cue_source(self, i):
        """切上 PGM 后：待机的视频片从第一帧开始播（正在播的不动）。"""
        try:
            self.sources[i].flush()      # 清掉切源前采到的旧音频，保证声音从这一刻起
        except Exception:  # noqa: BLE001
            pass
        try:
            s = self.sources[i]
            if getattr(s, "standby", False):
                s.play_from_start()
        except Exception:  # noqa: BLE001
            pass

    def auto(self):
        """按当前选定的转场类型把 PVW 送上 PGM。"""
        with self._lock:
            if self.trans is not None or self.pvw == self.pgm:
                return False
            if self.trans_type == "cut":
                self.pgm = self.pvw
                target = self.pgm
                cue = True
            else:
                target = None
                cue = False
                self.trans = {
                    "type": self.trans_type,
                    "dur": max(0.1, float(self.trans_dur)),
                    "t0": time.monotonic(),
                    "from": self.pgm,
                    "to": self.pvw,
                }
        if cue:
            self._cue_source(target)
        return True

    def set_transition(self, ttype=None, dur=None):
        if ttype in ("cut", "mix", "dip", "wipe"):
            self.trans_type = ttype
        if dur is not None:
            self.trans_dur = max(0.1, min(5.0, float(dur)))

    def set_ftb(self, on):
        self.ftb = bool(on)
        self.ftb_target = 1.0 if on else 0.0

    def set_key(self, name, on):
        if name not in self.keys:
            return
        if name == "logo" and on and not self.logo_loaded:
            p = self._abs(self.cfg.get("graphics", {}).get("logo", {}).get("path", ""))
            self.logo_loaded = self.gfx.load_logo(p)
            if not self.logo_loaded:
                return
        self.keys[name] = bool(on)

    def set_l3(self, title=None, sub=None):
        if title is not None:
            self.l3_title = str(title)[:60]
        if sub is not None:
            self.l3_sub = str(sub)[:80]

    def set_layer(self, slot, patch):
        """更新某个字幕槽位的属性（文字/颜色/字号/字体/偏移/开关）。"""
        if slot not in self.layers or not isinstance(patch, dict):
            return None
        cur = self.layers[slot]
        for k in ("text", "color", "font", "anchor", "img", "fit"):
            if k in patch and patch[k] is not None:
                cur[k] = str(patch[k])[:200]
        for k in ("size", "dx", "dy"):
            if k in patch and patch[k] is not None:
                try:
                    cur[k] = int(float(patch[k]))
                except Exception:
                    pass
        for k in ("on", "bg"):
            if k in patch and patch[k] is not None:
                cur[k] = bool(patch[k])
        cur["size"] = max(10, min(2160, cur["size"]))
        cur["dx"] = max(-3000, min(3000, cur["dx"]))
        cur["dy"] = max(-3000, min(3000, cur["dy"]))
        self._persist_layers()
        return cur

    def set_layers_all(self, on):
        """字幕总开关：一次把 9 个槽位全部点亮 / 全部关掉。"""
        for cur in self.layers.values():
            cur["on"] = bool(on)
        self._persist_layers()
        return bool(on)

    def _persist_layers(self):
        path = self.cfg.get("_path")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            data["layers"] = self.layers
            with open(path, "w", encoding="utf-8") as f:
                json.dump({k: v for k, v in data.items() if not str(k).startswith("_")},
                          f, ensure_ascii=False, indent=2)
        except Exception as e:
            print("[engine] 保存字幕属性失败:", e)

    def set_subtitle(self, on=None, text=None):
        if on is not None:
            self.sub_on = bool(on)
        if text is not None:
            self.sub_text = str(text)[:120]
        return self.sub_on

    def vtr(self, i, action, value=None):
        """视频播放控制：play / pause / toggle / restart / seek。"""
        if not (0 <= i < len(self.sources)):
            return False
        s = self.sources[i]
        if not s.is_file:
            return False
        if action == "play":
            return s.play_from_start() if getattr(s, "standby", False) else s.resume()
        if action == "pause":
            return s.pause()
        if action == "toggle":
            if getattr(s, "standby", False):
                return s.play_from_start()
            return s.resume() if s.paused else s.pause()
        if action == "restart":
            return s.restart()
        if action == "stop":
            return s.stop_standby()
        if action == "seek":
            return s.seek(float(value or 0))
        return False

    def set_vtr_file(self, i, rel):
        """给视频播放器换片源（assets/video 下已上传的文件）。"""
        if not (0 <= i < len(self.sources)):
            return {"ok": False, "error": "bad index"}
        s = self.sources[i]
        if not s.is_file:
            return {"ok": False, "error": "not a file source"}
        rel = (rel or "").strip()
        if not rel:
            return {"ok": False, "error": "empty path"}
        root = os.path.abspath(os.path.join(os.getcwd(), "assets", "video"))
        full = os.path.abspath(os.path.join(os.getcwd(), rel))
        if not full.startswith(root + os.sep):
            return {"ok": False, "error": "bad path"}
        if not os.path.isfile(full):
            return {"ok": False, "error": "文件不存在"}
        s.set_file(full)
        return {"ok": True, "i": i, "path": rel, "duration": round(s.duration, 1)}

    def set_record(self, on):
        """录制只控制"录不录文件"：编码器与推流照常跑，开关录制不影响输出。"""
        if on:
            if not self.out.recording:
                self.out.start_record()
        elif self.out.recording:
            self.out.stop_record()
        return self.out.recording

    def set_rtmp(self, url, index=0):
        """改推流地址：现在推流是独立进程，只重连这一路，录制完全不受影响。"""
        self.out.set_rtmp(url, index)
        self._persist_output()
        return self.out.rtmps

    def set_push(self, index, on):
        """单独开关某一路推流，不影响录制和其他路。"""
        r = self.out.set_push(index, on)
        self._persist_output()
        return r

    def _persist_output(self):
        path = self.cfg.get("_path")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            data.setdefault("output", {})["rtmps"] = list(self.out.rtmps)
            data["output"]["push_on"] = list(self.out.push_on)
            data["output"].pop("rtmp", None)
            with open(path, "w", encoding="utf-8") as f:
                json.dump({k: v for k, v in data.items() if not str(k).startswith("_")},
                          f, ensure_ascii=False, indent=2)
        except Exception as e:
            print("[engine] 保存推流地址失败:", e)

    def set_gain(self, i, value):
        """单路推子：0.0~1.5（末路是本地音频文件）。"""
        if not (0 <= i < len(self.trim)):
            return None
        try:
            v = float(value)
        except (TypeError, ValueError):
            return None
        self.trim[i] = max(0.0, min(1.5, v))
        self._persist_trim()
        return self.trim[i]

    def set_mute(self, i, on):
        """单路开关。跟随状态下动开关 = 切到手工混音：先全部静音，再按这次点击设置。"""
        if not (0 <= i < len(self.mute)):
            return None
        if self.audio_follow:
            self.audio_follow = False
            for k in range(self.nch):
                self.mute[k] = True
        self.mute[i] = bool(on)
        self._persist_trim()
        return self.mute[i]

    def set_audio(self, follow=None, master=None):
        if follow is not None:
            follow = bool(follow)
            if follow != self.audio_follow:
                self.audio_follow = follow
                if not follow:
                    # 取消跟随：按规矩全部静音，从零开始手工开关
                    for k in range(self.nch):
                        self.mute[k] = True
                self._persist_trim()
        if master is not None:
            self.master = max(0.0, min(1.0, float(master)))

    def set_audio_file(self, action="status", path=None, loop=None):
        """本地音频文件：load / play / stop / loop / status。"""
        if action == "load":
            p = self._abs(path or "")
            r = self.afile.load(p)
            self.audio_path = self.afile.path
            self._persist_trim()
            return r
        if action == "play":
            return {"ok": self.afile.play(loop)}
        if action == "stop":
            return {"ok": self.afile.stop()}
        if action == "loop":
            self.afile.loop = bool(loop)
            return {"ok": True}
        return {"ok": True}

    def set_linein_device(self, dev):
        """切换 USB 声卡 / 现场调音台输入设备，立即生效。"""
        self.linein_device = (dev or "").strip()
        self.linein.set_device(self.linein_device)
        self._persist_trim()
        return self.linein_device

    def _persist_trim(self):
        path = self.cfg.get("_path")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            au = data.setdefault("audio", {})
            au["trim"] = [round(t, 3) for t in self.trim]
            au["mute"] = list(self.mute)
            au["follow_program"] = bool(self.audio_follow)
            if self.linein_device:
                au["usb_device"] = self.linein_device
            if self.afile.path:
                try:
                    au["file"] = os.path.relpath(self.afile.path, os.getcwd()).replace("\\", "/")
                except ValueError:
                    au["file"] = self.afile.path
            with open(path, "w", encoding="utf-8") as f:
                json.dump({k: v for k, v in data.items() if not str(k).startswith("_")},
                          f, ensure_ascii=False, indent=2)
        except Exception as e:
            print("[engine] 保存推子失败:", e)

    def reconnect(self, i=None):
        targets = self.sources if i is None else [self.sources[i]]
        for s in targets:
            s.reconnect()

    def set_source_input(self, i, url=None, kind=None):
        """运行中改某一路网络流地址，立即生效，不影响其他七路与正在播出的画面。"""
        if not (0 <= i < len(self.sources)):
            return {"ok": False, "error": "序号越界"}
        url = (url or "").strip()
        if url and not any(url.lower().startswith(p + "://")
                           for p in ("rtsp", "rtmp", "http", "https", "srt", "udp")):
            return {"ok": False, "error": "地址需以 rtsp:// rtmp:// http:// srt:// udp:// 开头"}
        ok = self.sources[i].set_input(url or None, kind or None)
        if not ok:
            return {"ok": False, "error": "该路不是网络信号，不能改地址"}
        self._persist_source(i, url, kind)
        return {"ok": True, "input": self.sources[i].cfg.get("input", "")}

    def _persist_source(self, i, url, kind):
        """把新地址写回 config.json，避免重启后丢失。"""
        try:
            sc = self.cfg["sources"][i]
            if url:
                sc["input"] = url
            if kind:
                sc["input_type"] = kind
            path = self.cfg.get("_path") or "config.json"
            tmp = path + ".tmp"
            data = {k: v for k, v in self.cfg.items() if not k.startswith("_")}
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception:  # noqa: BLE001
            pass       # 写盘失败不影响运行，只是重启后回退到旧值

    # ---------------- 主循环 ----------------
    def _run(self):
        period = 1.0 / self.fps
        nxt = time.monotonic()
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                self._tick()
                self.ticks += 1
            except Exception as exc:  # noqa: BLE001
                print(f"[engine] tick error: {exc}")
            cost = time.monotonic() - t0
            if cost > period * 1.2:
                self.slow_ticks += 1
            nxt += period
            d = nxt - time.monotonic()
            if d > 0:
                time.sleep(d)
            elif d < -0.5:
                nxt = time.monotonic()

    def _live_frame(self, i):
        f, age = self.sources[i].get_frame()
        if f is None:
            return None
        # 暂停的播放器保持冻结画面，不算断流
        if age > 2.0 and not self.sources[i].paused:
            return None
        return f

    def _tick(self):
        now = time.monotonic()
        state = self._gfx_state()

        # 1) 转场推进
        frame = None
        with self._lock:
            trans = self.trans
            pgm = self.pgm
            pvw = self.pvw

        if trans is not None:
            t = (now - trans["t0"]) / trans["dur"]
            if t >= 1.0:
                with self._lock:
                    self.pgm = trans["to"]
                    self.trans = None
                frame = self._frame_of(trans["to"])
                frame = frame.copy()
                self._cue_source(trans["to"])   # 转场落定：待机片从这里起播
            else:
                a = self._frame_of(trans["from"])
                b = self._frame_of(trans["to"])
                frame = self._blend(a, b, max(0.0, t), trans["type"])
        else:
            frame = self._frame_of(pgm).copy()

        # 2) 淡黑（FTB）
        if self.ftb_level > 0.001:
            frame = (frame.astype(np.float32) * (1.0 - self.ftb_level)).astype(np.uint8)
        step = 1.0 / (0.6 * self.fps)
        if self.ftb_level < self.ftb_target:
            self.ftb_level = min(self.ftb_target, self.ftb_level + step)
        elif self.ftb_level > self.ftb_target:
            self.ftb_level = max(self.ftb_target, self.ftb_level - step)

        # 3) 键控包装（台标 / 字幕条 / 时钟）
        self.gfx.apply(frame, state)

        self.pgm_frame = frame
        pv = self._live_frame(pvw)
        self.pvw_frame = pv if pv is not None else self.gfx.build_slate(
            self.sources[pvw].name, time.strftime("%H:%M:%S"))

        # 严格按真实时间向编码器送帧：合成来不及时补发同一帧，保证永远是 25 帧/秒。
        # 编码器里画面时间轴 = 帧数×40ms，声音时间轴 = 采样数/48000，两者恒等，
        # 声音也是一帧一块，所以无论负载多高、切多少次信号都不会越跑越偏。
        self._emit_paced(frame)

    def _emit_paced(self, frame):
        period = 1.0 / float(self.fps)
        now = time.monotonic()
        if not self._emit_t:
            self._emit_t = now - period
        due = int((now - self._emit_t) / period)
        if due > 6:                    # 落后太多（卡了 0.24 秒以上）：不补一大串，就地重新对齐
            self._emit_t = now - period
            due = 1
        if due < 1:
            due = 1
        for _ in range(due):
            self.out.write_video(frame)
        self._emit_t += due * period

    def _gfx_state(self):
        # 字幕条滑入/滑出
        step = 1.0 / (0.35 * self.fps)
        target = 1.0 if self.keys["l3"] else 0.0
        if self.l3_anim < target:
            self.l3_anim = min(target, self.l3_anim + step)
        elif self.l3_anim > target:
            self.l3_anim = max(target, self.l3_anim - step)
        return {
            "logo_on": self.keys["logo"],
            "l3_on": self.l3_anim > 0.001,
            "l3_title": self.l3_title,
            "l3_sub": self.l3_sub,
            "l3_dx": int(-36 * (1.0 - self.l3_anim)),
            "l3_alpha": min(1.0, self.l3_anim * 1.4),
            "clock_on": self.keys["clock"],
            "clock_text": time.strftime("%H:%M:%S"),
            "sub_on": self.sub_on,
            "sub_text": self.sub_text,
            "layers": self.layers,
        }

    def _frame_of(self, i):
        f = self._live_frame(i)
        if f is not None:
            return f
        return self.gfx.build_slate(self.sources[i].name, time.strftime("%H:%M:%S"))

    def _blend(self, a, b, t, kind):
        if kind == "mix":
            return self._mix(a, b, t)
        if kind == "dip":
            black = _black(self.w, self.h)
            if t < 0.5:
                return self._mix(a, black, t * 2)
            return self._mix(black, b, (t - 0.5) * 2)
        if kind == "wipe":
            return self._wipe(a, b, t)
        return b.copy()

    def _mix(self, a, b, t):
        if t <= 0:
            return a.copy()
        if t >= 1:
            return b.copy()
        out = a.astype(np.float32)
        out *= (1.0 - t)
        tmp = b.astype(np.float32)
        tmp *= t
        out += tmp
        return out.astype(np.uint8)

    def _wipe(self, a, b, t, feather=36):
        out = a.copy()
        x = int(t * (self.w + feather))
        edge = min(self.w, x)
        if edge > 0:
            out[:, :edge] = b[:, :edge]
        fe = min(feather, self.w - edge) if edge < self.w else 0
        if fe > 0:
            alpha = np.linspace(0, 1, fe, dtype=np.float32)[None, :, None]
            strip_a = a[:, edge:edge + fe].astype(np.float32)
            strip_b = b[:, edge:edge + fe].astype(np.float32)
            out[:, edge:edge + fe] = (strip_a * (1 - alpha) + strip_b * alpha).astype(np.uint8)
        return out

    # ---------------- 音频 ----------------
    @staticmethod
    def _pk(cur, peak):
        """电平表：快起慢落。"""
        return peak if peak > cur else cur * 0.82 + peak * 0.18

    # ---------------- 控制端低延迟监听 ----------------
    def add_pcm_listener(self, maxsize=8):
        """登记一个监听者：每 40ms 收到一块与播出完全相同的 PCM（s16le 立体声）。

        直接复用混音结果，不走 MP3 编码和浏览器播放缓冲，切换后约 0.1 秒就听到新信号。
        """
        q = queue.Queue(maxsize=maxsize)
        with self._pcm_lock:
            self._pcm_subs.append(q)
        return q

    def remove_pcm_listener(self, q):
        with self._pcm_lock:
            if q in self._pcm_subs:
                self._pcm_subs.remove(q)

    def _publish_pcm(self, pcm):
        with self._pcm_lock:
            subs = list(self._pcm_subs)
        for q in subs:
            try:
                q.put_nowait(pcm)
            except queue.Full:          # 客户端跟不上就丢最旧的，绝不拖慢混音
                try:
                    q.get_nowait()
                    q.put_nowait(pcm)
                except Exception:       # noqa: BLE001
                    pass

    def _audio_loop(self):
        """按真实时间每 40ms 混一块送出（与画面同长度）。

        画面那边已改成按真实到达时间打时间戳，两条时间轴都以真实时间为准，
        所以负载高低、切多少次信号都不会累积错位；目标源在切换时还会清一次队列。
        """
        period = self._ablock / float(self.rate)
        nxt = time.monotonic()
        while not self._stop.is_set():
            try:
                pcm = self._mix_audio(self._ablock)
            except Exception as exc:  # noqa: BLE001
                print(f"[engine] audio error: {exc}")
                time.sleep(period)
                continue
            self.out.write_audio(pcm)
            self._publish_pcm(pcm)
            nxt += period
            d = nxt - time.monotonic()
            if d > 0:
                time.sleep(d)
            elif d < -0.25:          # 落后超过 1/4 秒才重新对齐，避免频繁丢块造成声音一顿一顿
                nxt = time.monotonic()

    def _mix_audio(self, block):
        """混一块音频（每声道 block 个采样），由合成循环每帧调用一次，与画面严格 1:1。"""
        period = block / float(self.rate)
        n = len(self.sources)
        silent = bytes(block * 4)
        fi = n + 1                      # 末路：本地音频文件
        while True:                     # 单次执行（保持原有缩进结构）
            pgm = self.pgm
            # 跟随 PGM：交叉淡化按当前转场时长走，声音不抢在画面之前切完
            step = min(0.6, period / max(0.15, float(self.trans_dur)))
            for i in range(n):
                want = 1.0 if (not self.audio_follow or i == pgm) else 0.0
                g_i = self.gains[i + 1]
                g_i += (want - g_i) * step
                if abs(want - g_i) < 0.004:
                    g_i = want
                self.gains[i + 1] = g_i
            acc = None
            follow = self.audio_follow
            # 通道 0：USB 声卡 / 现场调音台；跟随 PGM 时一律哑掉（只放正在播出的那一路）
            li = self.linein.pop(block * 4)
            g0 = 0.0 if follow else self.master * self.trim[0] * (0.0 if self.mute[0] else 1.0)
            if li is None or not li.size:
                self.levels[0] *= 0.8
                self.out_levels[0] *= 0.8
            else:
                peak = float(np.abs(li).max()) / 32768.0
                self.levels[0] = self._pk(self.levels[0], peak)
                self.out_levels[0] = self._pk(self.out_levels[0], peak * g0)
                if g0 >= 0.004:
                    acc = li.astype(np.float32) * g0
            for i, s in enumerate(self.sources):
                data = s.pop_audio(block)
                ch = i + 1
                if follow:
                    # 跟随 PGM：只有正在播出的那一路出声，其他路全静音（不受各自开关影响）
                    g = self.gains[ch] * self.master * self.trim[ch] if i == pgm else 0.0
                else:
                    g = self.gains[ch] * self.master * self.trim[ch] * (0.0 if self.mute[ch] else 1.0)
                if data is None or not data.size:
                    self.levels[ch] *= 0.8
                    self.out_levels[ch] *= 0.8
                    continue
                peak = float(np.abs(data).max()) / 32768.0
                self.levels[ch] = self._pk(self.levels[ch], peak)              # 输入电平
                self.out_levels[ch] = self._pk(self.out_levels[ch], peak * g)  # 实际出门电平
                if g < 0.004:
                    continue
                v = data.astype(np.float32) * g
                acc = v if acc is None else acc + v
            # 末路：本地音频文件（跟随 PGM 时同样哑掉）
            fa = self.afile.read(block * 4)
            gf = 0.0 if follow else self.master * self.trim[fi] * (0.0 if self.mute[fi] else 1.0)
            if fa is None:
                self.levels[fi] *= 0.8
                self.out_levels[fi] *= 0.8
            else:
                fdat = np.frombuffer(fa, dtype=np.int16)
                if fdat.size:
                    peak = float(np.abs(fdat).max()) / 32768.0
                    self.levels[fi] = self._pk(self.levels[fi], peak)
                    self.out_levels[fi] = self._pk(self.out_levels[fi], peak * gf)
                    if gf >= 0.004:
                        v = fdat.astype(np.float32) * gf
                        acc = v if acc is None else acc + v
                else:
                    self.levels[fi] *= 0.8
                    self.out_levels[fi] *= 0.8
            if acc is None:
                pcm = silent
                self.out_level *= 0.82
                self.out_level_l *= 0.82
                self.out_level_r *= 0.82
            else:
                a2 = acc[: len(acc) // 2 * 2].reshape(-1, 2)
                pl = float(np.abs(a2[:, 0]).max()) / 32768.0 if a2.size else 0.0
                pr = float(np.abs(a2[:, 1]).max()) / 32768.0 if a2.size else 0.0
                self.out_level_l = min(1.0, self._pk(self.out_level_l, pl))
                self.out_level_r = min(1.0, self._pk(self.out_level_r, pr))
                self.out_level = max(self.out_level_l, self.out_level_r)
                pcm = np.clip(acc, -32768, 32767).astype(np.int16).tobytes()
            return pcm

    # ---------------- 状态 ----------------
    def snapshot(self):
        with self._lock:
            trans = dict(self.trans) if self.trans else None
            pgm = self.pgm
            pvw = self.pvw
        progress = 0.0
        if trans:
            progress = min(1.0, (time.monotonic() - trans["t0"]) / trans["dur"])
        return {
            "ok": True,
            "uptime": int(time.time() - self.started_at) if self.started_at else 0,
            "video": {"width": self.w, "height": self.h, "fps": self.fps},
            "sources": [s.status() for s in self.sources],
            "pgm": pgm,
            "pvw": pvw,
            "transition": {
                "type": self.trans_type,
                "duration": round(self.trans_dur, 2),
                "active": trans is not None,
                "progress": round(progress, 3),
                "from": trans["from"] if trans else pgm,
                "to": trans["to"] if trans else pgm,
            },
            "ftb": self.ftb,
            "keys": dict(self.keys),
            "l3": {"title": self.l3_title, "sub": self.l3_sub},
            "subtitle": {"on": self.sub_on, "text": self.sub_text},
            "layers": self.layers,
            "audio": {"enabled": self.audio_enabled, "follow": self.audio_follow,
                      "master": round(self.master, 2), "trim": [round(t, 2) for t in self.trim],
                      "mute": list(self.mute),
                      "levels": [round(min(1.0, v), 3) for v in self.levels],
                      "out_levels": [round(min(1.0, v), 3) for v in self.out_levels],
                      "linein": self.linein.status(),
                      "afile": self.afile.status(),
                      "out_level": round(min(1.0, self.out_level), 3),
                      "out_level_l": round(min(1.0, self.out_level_l), 3),
                      "out_level_r": round(min(1.0, self.out_level_r), 3)},
            "output": self.out.status(),
            "sys": self.sys_status(),
            "perf": {"ticks": self.ticks, "slow_ticks": self.slow_ticks},
        }

    def sys_status(self):
        """CPU / 内存占用，1 秒采样一次（读 /proc，不依赖 psutil）。"""
        now = time.monotonic()
        if self._sys_cache and now - self._sys_t < 1.0:
            return self._sys_cache
        cpu = 0.0
        mem_pct = 0.0
        mem_used = 0
        mem_total = 0
        try:
            with open("/proc/stat", "r") as f:
                parts = [int(x) for x in f.readline().split()[1:9]]
            idle = parts[3] + parts[4]
            total = sum(parts)
            if self._cpu_last is not None:
                dt = total - self._cpu_last[0]
                di = idle - self._cpu_last[1]
                if dt > 0:
                    cpu = max(0.0, min(100.0, 100.0 * (1.0 - di / dt)))
            self._cpu_last = (total, idle)
        except Exception:
            pass
        try:
            info = {}
            with open("/proc/meminfo", "r") as f:
                for line in f:
                    k, _, v = line.partition(":")
                    info[k] = int(v.split()[0])
            mem_total = info.get("MemTotal", 0)
            avail = info.get("MemAvailable", info.get("MemFree", 0))
            mem_used = max(0, mem_total - avail)
            if mem_total:
                mem_pct = 100.0 * mem_used / mem_total
        except Exception:
            pass
        res = {"cpu": round(cpu, 1), "mem": round(mem_pct, 1),
               "mem_used_mb": mem_used // 1024, "mem_total_mb": mem_total // 1024}
        self._sys_cache = res
        self._sys_t = now
        return res

    # ---------------- 工具 ----------------
    def _abs(self, p):
        import os
        if not p:
            return ""
        if os.path.isabs(p):
            return p
        base = self.cfg.get("_base_dir") or os.getcwd()
        return os.path.join(base, p)