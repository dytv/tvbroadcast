"""局域网控制台：HTTP API + MJPEG 监视画面。

导播员在任意一台联网电脑上用浏览器打开 http://<主机IP>:8765 即可操作，
不需要在被控机装客户端；多画面/PGM/PVW 用 MJPEG 走内网，延迟约 100~200ms。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue
from urllib.parse import parse_qs, unquote, urlparse

import numpy as np
from PIL import Image, ImageDraw

from .engine import list_capture_devices
from .overlay import _find, _BOLD, _REGULAR

UI_DIR = os.path.join(os.path.dirname(__file__), "ui")
MIME = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8", ".png": "image/png",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
        ".svg": "image/svg+xml", ".ico": "image/x-icon",
        ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
        ".aac": "audio/aac", ".flac": "audio/flac", ".ogg": "audio/ogg",
        ".opus": "audio/ogg", ".wma": "audio/x-ms-wma",
        ".mp4": "video/mp4", ".ts": "video/mp2t", ".m4v": "video/mp4",
        ".webm": "video/webm"}

REC_EXT = (".mp4", ".ts", ".m4v")

UPLOAD_REL = os.path.join("assets", "uploads")
UPLOAD_DIR = os.path.join(os.getcwd(), UPLOAD_REL)
AUDIO_REL = os.path.join("assets", "audio")
AUDIO_DIR = os.path.join(os.getcwd(), AUDIO_REL)
AUDIO_EXT = (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma")

VIDEO_REL = os.path.join("assets", "video")
VIDEO_DIR = os.path.join(os.getcwd(), VIDEO_REL)
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".mkv", ".webm", ".ts", ".avi", ".flv", ".wmv", ".mpg", ".mpeg")
MAX_VIDEO = 3 * 1024 * 1024 * 1024      # 3GB，够放一档成片

# 手机扫码上传页（同一台机器上打开，无需登录，仅局域网可用）
UPLOAD_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>导播图片上传</title>
<style>
 body{margin:0;background:#0b0d11;color:#e8edf5;font:15px/1.5 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
      padding:18px 16px 40px}
 h2{font-size:17px;margin:0 0 4px;letter-spacing:1px}
 p.tip{color:#8b95a5;font-size:13px;margin:0 0 16px}
 label.pick{display:flex;align-items:center;justify-content:center;height:96px;border:1px dashed #3a4a63;
      border-radius:10px;background:#14181f;color:#cfd9e6;font-size:15px;margin-bottom:14px}
 input[type=file]{display:none}
 #pv{width:100%;border-radius:8px;margin-bottom:12px;display:none}
 #msg{font-size:13px;color:#8b95a5;min-height:20px}
 .ok{color:#5fe08f}.err{color:#ff8a8a}
 #list{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:18px}
 #list img{width:100%;height:74px;object-fit:cover;border-radius:6px;border:1px solid #252b35}
</style></head><body>
<h2>导播素材上传</h2>
<p class="tip">图片：拍照或从相册选，上传后自动设为当前选中的全屏图片槽位。<br>音频：从文件里选 mp3/wav，上传后出现在调音台的本地音频列表。<br>视频：从相册或文件里选，上传后可直接在视频播放器上播出。</p>
<label class="pick" for="f">📷 上传图片</label>
<input type="file" id="f" accept="image/*">
<label class="pick" for="f2">🎵 上传音频（mp3 / wav / m4a）</label>
<input type="file" id="f2" accept="audio/*,.mp3,.wav,.m4a,.aac,.flac,.ogg">
<label class="pick" for="f3">🎬 上传视频（mp4 / mov / mkv）</label>
<input type="file" id="f3" accept="video/*,.mp4,.mov,.mkv,.m4v,.ts">
<img id="pv" alt="">
<div id="msg"></div>
<div id="list"></div>
<script>
const T=new URLSearchParams(location.search).get('t')||'';   // 扫码链接里的上传令牌
const f=document.getElementById('f'),pv=document.getElementById('pv'),msg=document.getElementById('msg');
function say(t,cls){msg.textContent=t;msg.className=cls||'';}
async function shrink(file,max){          // 先在本机压到最长边 max，省流量也够清晰
  const bmp=await createImageBitmap(file);
  const s=Math.min(1,max/Math.max(bmp.width,bmp.height));
  const c=document.createElement('canvas');
  c.width=Math.round(bmp.width*s); c.height=Math.round(bmp.height*s);
  c.getContext('2d').drawImage(bmp,0,0,c.width,c.height);
  return c.toDataURL('image/jpeg',0.92);
}
f.onchange=async()=>{
  const file=f.files[0]; if(!file) return;
  try{
    say('处理中…');
    const data=await shrink(file,1920);
    pv.src=data; pv.style.display='block';
    say('上传中…');
    const r=await fetch('/api/upload',{method:'POST',headers:{'Content-Type':'application/json','X-Token':T},
      body:JSON.stringify({name:file.name,data})});
    const j=await r.json();
    if(j&&j.ok){ say('上传成功：'+j.path,'ok'); loadList(); }
    else say('失败：'+((j&&j.error)||'未知错误'),'err');
  }catch(e){ say('失败：'+e.message,'err'); }
};
/* 音频：原始字节直传，不做 base64 */
const f2=document.getElementById('f2');
f2.onchange=async()=>{
  const file=f2.files[0]; if(!file) return;
  if(file.size>60*1024*1024){ say('文件过大（上限 60MB）','err'); return; }
  try{
    say('上传中… '+(file.size/1048576).toFixed(1)+'MB');
    const r=await fetch('/api/upload_audio',{method:'POST',
      headers:{'Content-Type':'application/octet-stream','X-Filename':encodeURIComponent(file.name),'X-Token':T},
      body:file});
    const j=await r.json();
    if(j&&j.ok) say('音频上传成功：'+file.name+'，回到导播台即可选用','ok');
    else say('失败：'+((j&&j.error)||'未知错误'),'err');
  }catch(e){ say('失败：'+e.message,'err'); }
  finally{ f2.value=''; }
};
/* 视频：原始字节流式上传，带进度，可自动切到指定播放器 */
const f3=document.getElementById('f3');
f3.onchange=()=>{
  const file=f3.files[0]; if(!file) return;
  const vi=new URLSearchParams(location.search).get('vtr');
  const xhr=new XMLHttpRequest();
  xhr.open('POST','/api/upload_video');
  xhr.setRequestHeader('Content-Type','application/octet-stream');
  xhr.setRequestHeader('X-Filename',encodeURIComponent(file.name));
  xhr.setRequestHeader('X-Token',T);
  xhr.upload.onprogress=e=>{ if(e.lengthComputable) say('上传中 '+Math.round(e.loaded/e.total*100)+'%（'+(file.size/1048576).toFixed(1)+'MB）'); };
  xhr.onload=async()=>{
    try{
      const j=JSON.parse(xhr.responseText||'{}');
      if(!j.ok){ say('失败：'+(j.error||'未知错误'),'err'); return; }
      if(vi!==null){
        const r=await fetch('/api/vtr_file',{method:'POST',headers:{'Content-Type':'application/json','X-Token':T},
          body:JSON.stringify({i:+vi,path:j.path})});
        const k=await r.json();
        if(k&&k.ok) say('上传完成，已切到视频'+(+vi+1)+' 播放（'+(k.duration||0)+' 秒）','ok');
        else say('已上传，但切换失败：'+((k&&k.error)||''),'err');
      } else say('视频上传成功：'+j.name,'ok');
    }catch(e){ say('失败：'+e.message,'err'); }
    finally{ f3.value=''; }
  };
  xhr.onerror=()=>say('网络中断，上传失败','err');
  xhr.send(file);
};
async function loadList(){
  try{
    const r=await fetch('/api/uploads'+location.search,{cache:'no-store'}); const j=await r.json();
    document.getElementById('list').innerHTML=(j.files||[]).slice(0,9)
      .map(x=>`<img src="/${x.path}" alt="">`).join('');
  }catch(e){}
}
loadList();
</script></body></html>"""


def _upload_dir():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    return UPLOAD_DIR


def _list_uploads():
    d = _upload_dir()
    out = []
    for n in os.listdir(d):
        p = os.path.join(d, n)
        if os.path.isfile(p) and os.path.splitext(n)[1].lower() in (".png", ".jpg", ".jpeg", ".webp"):
            out.append({"name": n, "path": os.path.join(UPLOAD_REL, n).replace("\\", "/"),
                        "mtime": int(os.path.getmtime(p)), "size": os.path.getsize(p)})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def _audio_dir():
    os.makedirs(AUDIO_DIR, exist_ok=True)
    return AUDIO_DIR


def _list_audios():
    d = _audio_dir()
    out = []
    for n in os.listdir(d):
        p = os.path.join(d, n)
        if os.path.isfile(p) and os.path.splitext(n)[1].lower() in AUDIO_EXT:
            out.append({"name": n, "path": os.path.join(AUDIO_REL, n).replace("\\", "/"),
                        "mtime": int(os.path.getmtime(p)), "size": os.path.getsize(p)})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def _video_dir():
    os.makedirs(VIDEO_DIR, exist_ok=True)
    return VIDEO_DIR


def _list_videos():
    d = _video_dir()
    out = []
    for n in os.listdir(d):
        p = os.path.join(d, n)
        if os.path.isfile(p) and os.path.splitext(n)[1].lower() in VIDEO_EXT:
            out.append({"name": n, "path": os.path.join(VIDEO_REL, n).replace("\\", "/"),
                        "mtime": int(os.path.getmtime(p)), "size": os.path.getsize(p)})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def _video_target(name):
    """根据上传文件名生成本地落盘路径（不做转码，ffmpeg 直接解）。"""
    ext = os.path.splitext(name or "")[1].lower()
    if ext not in VIDEO_EXT:
        ext = ".mp4"
    stem = re.sub(r'[\\/:*?"<>|\s\x00-\x1f]+', "_",
                  os.path.splitext(os.path.basename(name or "video"))[0])[:40] or "video"
    fn = time.strftime("%m%d_%H%M%S") + "_" + stem + ext
    return os.path.join(_video_dir(), fn)


def _assets_all():
    """维护面板文件管理用：三类素材一次全给。"""
    return {"img": _list_uploads(), "audio": _list_audios(), "video": _list_videos()}


def _asset_dir(kind):
    return {"img": (_upload_dir(), (".png", ".jpg", ".jpeg", ".webp")),
            "audio": (_audio_dir(), AUDIO_EXT),
            "video": (_video_dir(), VIDEO_EXT)}.get(kind, (None, ()))


def _asset_del(engine, kind, name):
    """删除素材；正在播出/正在采集的文件不允许删。"""
    d, exts = _asset_dir(kind)
    if d is None:
        return {"ok": False, "error": "未知类型"}
    base = os.path.basename((name or "").strip())
    full = os.path.normpath(os.path.join(d, base))
    if not base or not full.startswith(os.path.abspath(d) + os.sep) \
            or os.path.splitext(base)[1].lower() not in exts:
        return {"ok": False, "error": "文件名不合法"}
    if not os.path.isfile(full):
        return {"ok": False, "error": "文件不存在"}
    target = os.path.abspath(full)
    if kind == "video":
        for s in getattr(engine, "sources", []):
            try:
                p = s.cfg.get("input") or ""
                if p and not str(p).startswith(("rtsp", "rtmp", "http", "srt")) \
                        and os.path.abspath(p) == target:
                    return {"ok": False, "error": f"{s.name} 正在播这个片子，先切走再删"}
            except Exception:  # noqa: BLE001
                pass
    if kind == "audio":
        try:
            if engine.afile.path and os.path.abspath(engine.afile.path) == target:
                return {"ok": False, "error": "这段音频正在播放，先停止再删"}
        except Exception:  # noqa: BLE001
            pass
    try:
        os.remove(full)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "name": base, "assets": _assets_all()}


def _list_recordings(record_dir):
    """录制节目列表（按时间倒序）。"""
    out = []
    root = os.path.abspath(record_dir or "recordings")
    if not os.path.isdir(root):
        return out
    for n in os.listdir(root):
        p = os.path.join(root, n)
        if not os.path.isfile(p) or os.path.splitext(n)[1].lower() not in REC_EXT:
            continue
        if n.startswith("_") or "_selftest" in n:
            continue
        out.append({"name": n, "url": "/media/" + n.replace("#", "%23"),
                    "mtime": int(os.path.getmtime(p)), "size": os.path.getsize(p)})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def _save_audio(name, raw):
    """音频文件原样落盘（不做转码，播放时由 ffmpeg 解码）。"""
    if not raw:
        raise ValueError("空文件")
    if len(raw) > 60 * 1024 * 1024:
        raise ValueError("文件过大（上限 60MB）")
    ext = os.path.splitext(name or "")[1].lower()
    if ext not in AUDIO_EXT:
        ext = ".mp3"
    stem = re.sub(r'[\\/:*?"<>|\s\x00-\x1f]+', "_", os.path.splitext(os.path.basename(name or "audio"))[0])[:40] or "audio"
    fn = time.strftime("%m%d_%H%M%S") + "_" + str(int(time.time() * 1000) % 1000) + "_" + stem
    path = os.path.join(_audio_dir(), fn + ext)
    with open(path, "wb") as f:
        f.write(raw)
    return os.path.join(AUDIO_REL, os.path.basename(path)).replace("\\", "/")


def _save_upload(name, data_url):
    """把手机/本机传来的 base64 图片落盘，返回相对路径。"""
    if "," in data_url[:200]:
        data_url = data_url.split(",", 1)[1]
    raw = base64.b64decode(data_url)
    if not raw:
        raise ValueError("空文件")
    if len(raw) > 24 * 1024 * 1024:
        raise ValueError("文件过大（上限 24MB）")
    im = Image.open(io.BytesIO(raw))
    im.load()
    alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
    if max(im.size) > 3840:
        s = 3840 / max(im.size)
        im = im.resize((max(1, int(im.width * s)), max(1, int(im.height * s))), Image.LANCZOS)
    stem = re.sub(r'[\\/:*?"<>|\s\x00-\x1f]+', "_", os.path.splitext(os.path.basename(name or "img"))[0])[:40] or "img"
    fn = time.strftime("%m%d_%H%M%S") + "_" + str(int(time.time() * 1000) % 1000) + "_" + stem
    path = os.path.join(_upload_dir(), fn + (".png" if alpha else ".jpg"))
    if alpha:
        im.convert("RGBA").save(path, "PNG")
    else:
        im.convert("RGB").save(path, "JPEG", quality=90)
    return os.path.join(UPLOAD_REL, os.path.basename(path)).replace("\\", "/")


class StreamHub:
    """统一渲染 MJPEG 画面，避免每个客户端各自编码。"""

    def __init__(self, engine, cfg):
        s = cfg.get("stream", {})
        self.engine = engine
        self.fps = int(s.get("fps", 10))
        self.pgm_w = int(s.get("pgm_width", 854))
        self.pvw_w = int(s.get("pvw_width", 480))
        self.mv_w = int(s.get("mv_width", 960))
        self.q = int(s.get("jpeg_quality", 72))
        self.subs = {"pgm": [], "pvw": [], "mv": []}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        # 控制端监听 PGM 声音：懒启动，第一台客户端点了才编码
        try:
            from .output import AudioTap
            self.audio = AudioTap(lambda: getattr(getattr(engine, "out", None), "relay", None))
        except Exception:
            self.audio = None
        # 码流监测：把 PGM 编好的流单独给控制端（HTTP-FLV），界面显示地址
        try:
            from .monitor import MonitorHub
            self.mon = MonitorHub(lambda: getattr(getattr(engine, "out", None), "relay", None))
        except Exception:
            self.mon = None
        self.bold = _find(_BOLD)
        self.reg = _find(_REGULAR)
        self._fonts = {}
        self.last = {"pgm": b"", "pvw": b"", "mv": b""}

    def font(self, size, bold=True):
        key = (size, bold)
        if key not in self._fonts:
            from PIL import ImageFont
            try:
                self._fonts[key] = ImageFont.truetype(self.bold if bold else self.reg, size)
            except Exception:
                self._fonts[key] = ImageFont.load_default()
        return self._fonts[key]

    # ---------- 订阅 ----------
    def subscribe(self, name):
        q = Queue(maxsize=1)
        with self._lock:
            self.subs[name].append(q)
        return q

    def unsubscribe(self, name, q):
        with self._lock:
            if q in self.subs[name]:
                self.subs[name].remove(q)

    def _publish(self, name, data):
        with self._lock:
            subs = list(self.subs[name])
        for q in subs:
            try:
                q.get_nowait()
            except Exception:
                pass
            try:
                q.put_nowait(data)
            except Exception:
                pass

    # ---------- 渲染 ----------
    def start(self):
        threading.Thread(target=self._loop, name="mjpeg", daemon=True).start()

    def stop(self):
        self._stop.set()
        try:
            if getattr(self, "mon", None):
                self.mon.stop()
        except Exception:
            pass

    def _loop(self):
        period = 1.0 / self.fps
        nxt = time.monotonic()
        while not self._stop.is_set():
            try:
                snap = self.engine.snapshot()
                self._render_pgm(snap)
                self._render_pvw(snap)
                self._render_mv(snap)
            except Exception as exc:  # noqa: BLE001
                print(f"[stream] {exc}")
            nxt += period
            d = nxt - time.monotonic()
            if d > 0:
                time.sleep(d)
            else:
                nxt = time.monotonic()

    def _jpg(self, img, width):
        if img.width != width:
            h = int(img.height * width / img.width)
            img = img.resize((width, h), Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=self.q, subsampling=1)
        return buf.getvalue()

    def _to_img(self, frame):
        return Image.fromarray(np.ascontiguousarray(frame[..., ::-1]))

    def _render_pgm(self, snap):
        f = self.engine.pgm_frame
        if f is None:
            return
        data = self._jpg(self._to_img(f), self.pgm_w)
        self.last["pgm"] = data
        self._publish("pgm", data)

    def _render_pvw(self, snap):
        f = self.engine.pvw_frame
        if f is None:
            return
        data = self._jpg(self._to_img(f), self.pvw_w)
        self.last["pvw"] = data
        self._publish("pvw", data)

    def _render_mv(self, snap):
        """多画面：4 列 × N 行，无间隙（便于前端用 CSS 裁切成单格）。"""
        srcs = snap["sources"]
        n = max(1, len(srcs))
        cols = 4 if n > 4 else 2
        rows = (n + cols - 1) // cols
        cell_w = self.mv_w // cols
        cell_h = cell_w * 9 // 16
        W, H = cell_w * cols, cell_h * rows
        canvas = Image.new("RGB", (W, H), (12, 13, 16))
        d = ImageDraw.Draw(canvas)
        pgm = snap.get("pgm", -1)
        pvw = snap.get("pvw", -1)
        for i in range(n):
            x = (i % cols) * cell_w
            y = (i // cols) * cell_h
            src = srcs[i]
            frame = self.engine.sources[i].get_frame()[0] if i < len(self.engine.sources) else None
            if frame is None:
                tile = Image.new("RGB", (cell_w, cell_h), (22, 24, 28))
                td = ImageDraw.Draw(tile)
                td.text((cell_w // 2 - 42, cell_h // 2 - 10), "NO SIGNAL",
                        font=self.font(16, True), fill=(120, 128, 140))
            else:
                tile = self._to_img(frame).resize((cell_w, cell_h), Image.BILINEAR)
            canvas.paste(tile, (x, y))
            if i == pgm:
                color = (232, 48, 48)
            elif i == pvw:
                color = (32, 200, 96)
            else:
                color = None
            if color:
                d.rectangle([x, y, x + cell_w - 1, y + cell_h - 1], outline=color, width=3)
            tag = ("PGM " if i == pgm else ("PVW " if i == pvw else "")) + src["name"]
            f = self.font(13, True)
            tw = int(d.textlength(tag, font=f)) + 10
            d.rectangle([x, y + cell_h - 21, x + min(tw, cell_w), y + cell_h], fill=(0, 0, 0))
            d.text((x + 5, y + cell_h - 19), tag, font=f,
                   fill=color or (210, 216, 224))
            if src.get("state") != "live":
                d.text((x + 6, y + 6), src.get("state", "").upper(), font=self.font(13, True),
                       fill=(255, 190, 60))
        data = self._jpg(canvas, W)
        self.last["mv"] = data
        self._publish("mv", data)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    engine = None
    hub = None
    auth = {}
    _qr_cache = None

    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    # ---------- 登录认证 ----------
    @staticmethod
    def _pw_hash(salt, pw):
        return hashlib.sha256((salt + (pw or "")).encode("utf-8")).hexdigest()

    def _auth_ok(self):
        """整站 Basic 认证；手机扫码页用一次性令牌（只能上传，不能操作导播）。"""
        a = self.auth or {}
        if not a.get("hash"):          # 还没初始化密码就不拦
            return True
        u = urlparse(self.path)
        q = parse_qs(u.query)
        tok = (q.get("t") or [""])[0] or (self.headers.get("X-Token") or "")
        if tok and a.get("token") and secrets.compare_digest(tok, a["token"]):
            p = u.path
            if (p in ("/u", "/upload", "/api/uploads", "/api/audios", "/api/videos", "/api/vtr_file")
                    or p.startswith("/api/upload") or p.startswith("/live/") or p.startswith("/assets/")
                    or p.startswith("/stream/")):
                return True
        hdr = self.headers.get("Authorization") or ""
        if hdr.startswith("Basic "):
            try:
                raw = base64.b64decode(hdr[6:]).decode("utf-8")
            except Exception:  # noqa: BLE001
                raw = ""
            user, _, pw = raw.partition(":")
            if user == a.get("user") and secrets.compare_digest(self._pw_hash(a.get("salt", ""), pw),
                                                              a.get("hash", "")):
                return True
        body = "需要登录".encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Switcher", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:  # noqa: BLE001
            pass
        self.close_connection = True
        return False

    def _set_password(self, user, newpw):
        """改账号密码：更新内存 + 写回 config.json。"""
        a = self.auth
        a["user"] = user or a.get("user") or "admin"
        if not a.get("salt"):
            a["salt"] = secrets.token_hex(8)
        a["hash"] = self._pw_hash(a["salt"], newpw)
        cfg = self.engine.cfg
        cfg["auth"] = dict(a)
        path = cfg.get("_path")
        if path:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                data["auth"] = {k: v for k, v in a.items() if not str(k).startswith("_")}
                with open(path, "w", encoding="utf-8") as f:
                    json.dump({k: v for k, v in data.items() if not str(k).startswith("_")},
                              f, ensure_ascii=False, indent=2)
            except Exception as exc:  # noqa: BLE001
                print("[auth] 保存密码失败:", exc)
                return False
        return True

    def _save_cfg(self, key, value):
        """把一小段配置写回 config.json（不重启即生效的那些）。"""
        cfg = self.engine.cfg
        cfg[key] = value
        path = cfg.get("_path")
        if not path:
            return True
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = dict(cfg)
        data[key] = value
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump({k: v for k, v in data.items() if not str(k).startswith("_")},
                          f, ensure_ascii=False, indent=2)
        except Exception as exc:  # noqa: BLE001
            print("[cfg] 保存失败:", exc)
            return False
        return True

    # ---------- GET ----------
    def do_GET(self):
        if not self._auth_ok():
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._file(os.path.join(UI_DIR, "index.html"))
        if path == "/api/state":
            snap = self.engine.snapshot()
            if getattr(self.hub, "mon", None):
                snap["monitors"] = self.hub.mon.status(self._live_urls())
            return self._json(snap)
        if path in ("/u", "/upload"):
            return self._text(UPLOAD_PAGE, "text/html; charset=utf-8")
        if path == "/qr.png":
            return self._qr()
        if path == "/api/uploads":
            return self._json({"ok": True, "files": _list_uploads()})
        if path == "/api/audios":
            return self._json({"ok": True, "files": _list_audios()})
        if path == "/api/videos":
            return self._json({"ok": True, "files": _list_videos()})
        if path == "/api/audio_devs":
            devs = list_capture_devices()
            return self._json({"ok": True, "devs": devs,
                               "current": self.engine.linein_device,
                               "alive": self.engine.linein.alive})
        if path == "/api/auth_info":
            return self._json({"ok": True, "user": (self.auth or {}).get("user", "")})
        if path == "/api/assets_all":
            return self._json({"ok": True, "assets": _assets_all()})
        if path == "/api/recordings":
            return self._json({"ok": True, "files": _list_recordings(self.engine.out.record_dir)})
        if path.startswith("/media/"):
            rel = unquote(path[len("/media/"):])
            root = os.path.abspath(os.path.join(os.getcwd(), self.engine.out.record_dir))
            full = os.path.normpath(os.path.join(root, rel))
            if not full.startswith(root + os.sep):
                return self._json({"ok": False, "error": "bad path"}, 400)
            return self._media(full)
        if path.startswith("/assets/"):
            rel = path[len("/assets/"):]
            full = os.path.normpath(os.path.join(os.getcwd(), "assets", rel))
            root = os.path.normpath(os.path.join(os.getcwd(), "assets"))
            if not full.startswith(root + os.sep):
                return self._json({"ok": False, "error": "bad path"}, 400)
            return self._file(full)
        if path.startswith("/stream/"):
            name = path.rsplit("/", 1)[-1]
            if name in ("pgm.mp3", "audio.mp3"):
                return self._audio_stream()
            if name == "pgm.pcm":
                return self._pcm_stream()
            if name in ("mon1.mjpg", "mon2.mjpg"):
                return self._mon_stream(0)
            return self._mjpeg(name.replace(".mjpg", ""))
        if path.startswith("/live/"):
            low = "low" in path.rsplit("/", 1)[-1]
            return self._flv_stream(low)
        if path.startswith("/ui/"):
            return self._file(os.path.join(UI_DIR, path[4:]))
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._json({"ok": False, "error": "not found"}, 404)

    # ---------- POST ----------
    def do_POST(self):
        if not self._auth_ok():
            return
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        # 视频动辄几百 MB，必须边收边写盘，不能先读到内存
        if path == "/api/upload_video":
            return self._recv_video(length)
        raw = self.rfile.read(length) if length else b"{}"
        # 音频文件按原始字节上传（不走 base64，省内存也快）
        if path == "/api/upload_audio":
            name = unquote(self.headers.get("X-Filename") or "audio.mp3")
            try:
                rel = _save_audio(name, raw)
            except Exception as exc:  # noqa: BLE001
                return self._json({"ok": False, "error": str(exc)}, 400)
            return self._json({"ok": True, "path": rel, "files": _list_audios()})
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            body = {}
        e = self.engine
        try:
            if path == "/api/pvw":
                e.set_pvw(int(body.get("i", 0)))
            elif path in ("/api/pgm", "/api/cut"):
                e.cut(int(body.get("i", 0)))
            elif path == "/api/auto":
                e.auto()
            elif path == "/api/transition":
                e.set_transition(body.get("type"), body.get("duration"))
            elif path == "/api/ftb":
                e.set_ftb(bool(body.get("on")))
            elif path == "/api/key":
                if "name" in body:
                    e.set_key(body["name"], bool(body.get("on")))
                else:
                    for k in ("logo", "l3", "clock"):
                        if k in body:
                            e.set_key(k, bool(body[k]))
            elif path == "/api/l3":
                e.set_l3(body.get("title"), body.get("sub"))
            elif path == "/api/subtitle":
                e.set_subtitle(body.get("on"), body.get("text"))
            elif path == "/api/layer":
                r = e.set_layer(body.get("slot"), body)
                if r is None:
                    return self._json({"ok": False, "error": "unknown slot"}, 400)
            elif path == "/api/layers_all":
                e.set_layers_all(bool(body.get("on")))
            elif path == "/api/vtr":
                e.vtr(int(body.get("i", 0)), body.get("action", "toggle"), body.get("value"))
            elif path == "/api/recording_delete":
                name = (body.get("name") or "").strip()
                root = os.path.abspath(os.path.join(os.getcwd(), e.out.record_dir))
                full = os.path.normpath(os.path.join(root, os.path.basename(name)))
                if not name or not full.startswith(root + os.sep) \
                        or os.path.splitext(full)[1].lower() not in REC_EXT:
                    return self._json({"ok": False, "error": "bad name"}, 400)
                # 正在录制的文件不删，免得把输出管道写崩
                if e.out.recording and os.path.abspath(e.out.ts_path) == full:
                    return self._json({"ok": False, "error": "该文件正在录制中"}, 400)
                try:
                    os.remove(full)
                except FileNotFoundError:
                    return self._json({"ok": False, "error": "文件不存在"}, 404)
                except Exception as exc:  # noqa: BLE001
                    return self._json({"ok": False, "error": str(exc)}, 500)
                return self._json({"ok": True, "name": name,
                                   "files": _list_recordings(e.out.record_dir)})
            elif path == "/api/vtr_file":
                r = e.set_vtr_file(int(body.get("i", 0)), body.get("path"))
                if not r.get("ok"):
                    return self._json(r, 400)
            elif path == "/api/rtmp":
                e.set_rtmp(body.get("url", ""), body.get("index", 0))
            elif path == "/api/push":
                e.set_push(body.get("index", 0), bool(body.get("on")))
            elif path == "/api/monitor":
                mon = getattr(self.hub, "mon", None)
                if mon is None:
                    return self._json({"ok": False, "error": "no monitor"}, 400)
                if body.get("on"):
                    mon.open()
                else:
                    mon.close()
                self._save_cfg("monitors", {"on": bool(body.get("on"))})
                return self._json({"ok": True,
                                   "monitors": mon.status(self._live_urls())})
            elif path == "/api/gain":
                try:
                    gi = int(body.get("i", -1))
                except (TypeError, ValueError):
                    gi = -1
                r = e.set_gain(gi, body.get("value"))
                if r is None:
                    return self._json({"ok": False, "error": "bad gain"}, 400)
            elif path == "/api/mute":
                try:
                    mi = int(body.get("i", -1))
                except (TypeError, ValueError):
                    mi = -1
                r = e.set_mute(mi, body.get("on"))
                if r is None:
                    return self._json({"ok": False, "error": "bad channel"}, 400)
            elif path == "/api/afile":
                e.set_audio_file(body.get("action", "status"), body.get("path"), body.get("loop"))
            elif path == "/api/linein":
                e.set_linein_device(body.get("device"))
            elif path == "/api/maintain":
                return self._json(self._maintain(body.get("action", "status")))
            elif path == "/api/audio":
                e.set_audio(body.get("follow"), body.get("master"))
            elif path == "/api/record":
                e.set_record(bool(body.get("on")))
            elif path == "/api/reconnect":
                e.reconnect(body.get("i"))
            elif path == "/api/source_input":
                try:
                    idx = int(body.get("i", -1))
                except (TypeError, ValueError):
                    idx = -1
                r = e.set_source_input(idx, body.get("url"), body.get("kind"))
                if not r.get("ok"):
                    return self._json(r, 400)
            elif path == "/api/asset_delete":
                r = _asset_del(e, body.get("kind"), body.get("name"))
                if not r.get("ok"):
                    return self._json(r, 400)
                return self._json(r)
            elif path == "/api/auth_pass":
                old = body.get("old") or ""
                new = (body.get("new") or "").strip()
                usr = (body.get("user") or "").strip() or (self.auth.get("user") or "admin")
                if not secrets.compare_digest(self._pw_hash(self.auth.get("salt", ""), old),
                                              self.auth.get("hash", "")):
                    return self._json({"ok": False, "error": "原密码不正确"}, 400)
                if len(new) < 4:
                    return self._json({"ok": False, "error": "新密码至少 4 位"}, 400)
                if not self._set_password(usr, new):
                    return self._json({"ok": False, "error": "写入配置文件失败"}, 500)
                return self._json({"ok": True, "user": usr,
                                   "message": "已保存，下次打开页面请用新账号密码登录"})
            elif path == "/api/upload":
                try:
                    rel = _save_upload(body.get("name", "img"), body.get("data", ""))
                except Exception as exc:  # noqa: BLE001
                    return self._json({"ok": False, "error": str(exc)}, 400)
                return self._json({"ok": True, "path": rel, "files": _list_uploads()})
            else:
                return self._json({"ok": False, "error": "unknown api"}, 404)
        except Exception as exc:  # noqa: BLE001
            return self._json({"ok": False, "error": str(exc)}, 500)
        return self._json(e.snapshot())

    # ---------- 输出 ----------
    def _maintain(self, action):
        """维护动作：重启服务 / 重连信号 / 清理上传 / 查看状态。"""
        e = self.engine
        if action == "restart":
            # systemd 配了 Restart=always，进程自杀后会自动拉起
            threading.Timer(1.2, lambda: os._exit(0)).start()
            return {"ok": True, "message": "服务将在 1 秒后重启"}
        if action == "reconnect":
            e.reconnect()
            return {"ok": True, "message": "已重连全部信号源"}
        if action == "clean_uploads":
            d = _upload_dir()
            n = 0
            for name in os.listdir(d):
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    try:
                        os.remove(p)
                        n += 1
                    except OSError:
                        pass
            return {"ok": True, "message": f"已清理 {n} 张上传图片"}
        # 默认：状态总览
        try:
            import shutil
            du = shutil.disk_usage(os.getcwd())
            disk = {"total": round(du.total / 1073741824, 1),
                    "free": round(du.free / 1073741824, 1)}
        except Exception:
            disk = {}
        out = e.out.status()
        return {"ok": True, "info": {
            "uptime": int(time.time() - e.started_at) if e.started_at else 0,
            "disk": disk,
            "record_file": out.get("file", ""),
            "record_elapsed": out.get("elapsed", 0),
            "dropped": out.get("dropped", 0),
            "last_error": out.get("last_error", ""),
            "uploads": len(_list_uploads()),
            "rtmps": out.get("rtmps", []),
        }}

    def _text(self, text, ctype="text/plain; charset=utf-8"):
        data = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _recv_video(self, length):
        """流式接收视频：边读边写，内存占用固定 1MB，收完返回路径。"""
        name = unquote(self.headers.get("X-Filename") or "video.mp4")
        if length <= 0:
            return self._json({"ok": False, "error": "空文件"}, 400)
        if length > MAX_VIDEO:
            self.close_connection = True
            return self._json({"ok": False, "error": "文件过大（上限 3GB）"}, 413)
        try:
            full = _video_target(name)
            left = length
            with open(full, "wb") as fh:
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    fh.write(chunk)
                    left -= len(chunk)
            if left > 0:
                os.remove(full)
                self.close_connection = True
                return self._json({"ok": False, "error": "接收中断"}, 400)
        except Exception as exc:  # noqa: BLE001
            return self._json({"ok": False, "error": str(exc)}, 500)
        rel = os.path.join(VIDEO_REL, os.path.basename(full)).replace("\\", "/")
        return self._json({"ok": True, "path": rel, "name": os.path.basename(full),
                           "size": os.path.getsize(full), "files": _list_videos()})

    def _qr(self):
        host = self.headers.get("Host") or "127.0.0.1:8765"
        q = urlparse(self.path).query
        target = "/u"
        for kv in q.split("&"):
            if kv.startswith("u="):
                v = unquote(kv[2:])
                if v.startswith("/u"):
                    target = v
        url = f"http://{host}{target}"
        tok = (self.auth or {}).get("token")
        if tok:   # 扫码上传免登录：地址里带一次性令牌
            url += ("&" if "?" in target else "?") + "t=" + tok
        cache = self.__class__._qr_cache
        if cache and cache[0] == url:
            return self._binary(cache[1], "image/png")
        data = b""
        try:
            fd, tmp = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            p = subprocess.run(["qrencode", "-t", "PNG", "-s", "8", "-m", "2", "-o", tmp, url],
                               capture_output=True, timeout=6)
            if p.returncode == 0:
                with open(tmp, "rb") as fh:
                    data = fh.read()
            os.unlink(tmp)
        except Exception as exc:  # noqa: BLE001
            print("[qr]", exc)
        if not data:
            return self._json({"ok": False, "error": "qrencode missing"}, 500)
        self.__class__._qr_cache = (url, data)
        return self._binary(data, "image/png")

    def _binary(self, data, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _file(self, path):
        if not os.path.isfile(path):
            return self._json({"ok": False, "error": "missing"}, 404)
        with open(path, "rb") as fh:
            data = fh.read()
        ext = os.path.splitext(path)[1].lower()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _media(self, path):
        """音视频文件流式输出，支持 Range（回放可拖动进度）。"""
        if not os.path.isfile(path):
            return self._json({"ok": False, "error": "missing"}, 404)
        size = os.path.getsize(path)
        if size <= 0:
            return self._json({"ok": False, "error": "empty"}, 404)
        ext = os.path.splitext(path)[1].lower()
        ctype = MIME.get(ext, "application/octet-stream")
        start, end = 0, size - 1
        code = 200
        rng = (self.headers.get("Range") or "").strip()
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if "download=1" in (urlparse(self.path).query or ""):
            self.send_header("Content-Disposition",
                             f'attachment; filename="{os.path.basename(path)}"')
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                left = length
                while left > 0:
                    chunk = fh.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except Exception:
            pass

    def _mjpeg(self, name):
        if name not in self.hub.subs:
            return self._json({"ok": False, "error": "no stream"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        q = self.hub.subscribe(name)
        self.close_connection = True
        try:
            # 先给一张当前帧，避免客户端白屏
            first = self.hub.last.get(name)
            if first:
                self._part(first)
            while True:
                data = q.get(timeout=5)
                self._part(data)
        except Exception:
            pass
        finally:
            self.hub.unsubscribe(name, q)

    def _part(self, data):
        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                         + str(len(data)).encode() + b"\r\n\r\n")
        self.wfile.write(data)
        self.wfile.write(b"\r\n")

    def _mon_stream(self, idx=0):
        """码流监测画面的 MJPEG 输出（预览用）。"""
        mon = getattr(self.hub, "mon", None)
        if mon is None:
            return self._json({"ok": False, "error": "no monitor"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        last = None
        try:
            while True:
                data = mon.frame(idx)
                if data and data is not last:
                    last = data
                    self._part(data)
                time.sleep(0.12)
        except Exception:
            pass

    def _live_urls(self):
        """给控制端的 PGM 码流地址（带令牌，播放器直接打开就能看）。"""
        host = self.headers.get("Host") or f"{self.server.server_address[0]}:{self.server.server_port}"
        tok = (self.auth or {}).get("token") or ""
        tail = f"?t={tok}" if tok else ""
        return [f"http://{host}/live/pgm.flv{tail}",
                f"http://{host}/live/pgm_low.flv{tail}"]

    LOW_ARGS = ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-b:v", "500k", "-maxrate", "650k", "-bufsize", "1000k",
                "-vf", "scale=640:-2", "-c:a", "aac", "-b:a", "64k",
                "-ar", "44100", "-ac", "2", "-f", "flv", "pipe:1"]

    def _flv_stream(self, low=False):
        """PGM 实时码流（HTTP-FLV）：VLC / ffplay / 手机播放器直接打开。
        low=True 时转一路 360p 低码率，手机或窄带看更稳。"""
        relay = getattr(getattr(self.engine, "out", None), "relay", None)
        if relay is None:
            return self._json({"ok": False, "error": "no output"}, 503)
        args = self.LOW_ARGS if low else ["-c", "copy", "-f", "flv", "pipe:1"]
        sub = relay.add("PGM监测流", out_args=args, capture=True)
        q = sub["out_q"]
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/x-flv")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.flush()
            while True:
                try:
                    data = q.get(timeout=30)
                except Exception:
                    continue
                self.wfile.write(data)
                self.wfile.flush()
        except Exception:
            pass
        finally:
            try:
                relay.remove(sub)
            except Exception:
                pass

    def _pcm_stream(self):
        """控制端监听（低延迟）：直接下发混音 PCM，浏览器用 WebAudio 边收边播。

        不走 MP3 编码、不经过 <audio> 的播放缓冲，切换信号后约 0.1 秒就能听到新声音。
        """
        engine = self.engine
        add = getattr(engine, "add_pcm_listener", None)
        if add is None:
            return self._json({"ok": False, "error": "no audio"}, 404)
        q = add()
        rate = int(getattr(engine, "rate", 48000))
        ch = int(getattr(engine, "channels", 2))
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-pcm")
            self.send_header("X-Sample-Rate", str(rate))
            self.send_header("X-Channels", str(ch))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            while True:
                try:
                    data = q.get(timeout=15)
                except Exception:
                    continue
                self.wfile.write(data)
                self.wfile.flush()
        except Exception:
            pass
        finally:
            engine.remove_pcm_listener(q)

    def _audio_stream(self):
        """PGM 声音给控制端听（MP3 流）。"""
        tap = getattr(self.hub, "audio", None)
        if tap is None:
            return self._json({"ok": False, "error": "no audio"}, 404)
        q = tap.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"")     # 先把响应头刷出去，播放器才会开始拉流
            self.wfile.flush()
            while True:
                try:
                    data = q.get(timeout=15)
                except Exception:
                    continue
                self.wfile.write(data)
                self.wfile.flush()
        except Exception:
            pass
        finally:
            tap.unsubscribe(q)


def serve(engine, cfg):
    hub = StreamHub(engine, cfg)
    hub.start()
    Handler.engine = engine
    Handler.hub = hub
    # 上次开着的码流监测预览，重启后接着看
    try:
        m = cfg.get("monitors") or {}
        if isinstance(m, list):          # 兼容旧配置
            m = {"on": any(bool(x.get("on")) for x in m if isinstance(x, dict))}
        if m.get("on") and hub.mon:
            hub.mon.open()
            print("[mon] 已恢复 PGM 码流预览")
    except Exception as exc:  # noqa: BLE001
        print("[mon] 恢复监测失败:", exc)
    # 账号密码：首次启动自动生成，之后每次从 config.json 读
    a = dict(cfg.get("auth") or {})
    dirty = False
    if not a.get("user"):
        a["user"] = "admin"
        dirty = True
    if not a.get("salt"):
        a["salt"] = secrets.token_hex(8)
        dirty = True
    if not a.get("hash"):
        a["hash"] = Handler._pw_hash(a["salt"], "admin888")
        dirty = True
        print("[auth] 已生成默认账号：admin / admin888，请进维护面板修改")
    if not a.get("token"):
        a["token"] = secrets.token_hex(8)
        dirty = True
    cfg["auth"] = a
    Handler.auth = a
    if dirty and cfg.get("_path"):
        try:
            with open(cfg["_path"], "r", encoding="utf-8") as f:
                data = json.load(f)
            data["auth"] = {k: v for k, v in a.items() if not str(k).startswith("_")}
            with open(cfg["_path"], "w", encoding="utf-8") as f:
                json.dump({k: v for k, v in data.items() if not str(k).startswith("_")},
                          f, ensure_ascii=False, indent=2)
        except Exception as exc:  # noqa: BLE001
            print("[auth] 写配置失败:", exc)
    host = cfg.get("server", {}).get("host", "0.0.0.0")
    port = int(cfg.get("server", {}).get("port", 8765))
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    return httpd, hub