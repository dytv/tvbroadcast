# 技术架构

给接手维护的人看。看完应该能回答三个问题：一帧画面从哪来、怎么变成 PGM、最后怎么出去。

![信号链路](signal-flow.png)

---

## 1. 总览

```
SDI×4 ─┐
VTR×2 ─┼─► 8× FFmpeg 解码 ──rawvideo BGR24──┐
NET×2 ─┘   （独立进程，断流自愈）             │
                                            ▼
                                    Python 合成引擎
                            （25fps 定时器 + 只取最新帧）
                                            │
                      ┌─────────────────────┼─────────────────────┐
                      ▼                     ▼                     ▼
              叠加层 Pillow          PGM 预览 MJPEG        编码 FFmpeg
          （字幕/台标/全屏/时钟）        （/stream/*.mjpg）   x264 + AAC → FLV
                                                                  │
                                                        ┌─────────┴─────────┐
                                                        ▼                   ▼
                                                  本地 FlvRelay        多路订阅
                                                （HTTP-FLV 分发）   推流×3 / 录制 /
                                                                   PGM 音频监听 /
                                                                   码流监测
```

设计原则：**一路信号一个进程，任何一路挂了不影响其他路，也不影响 PGM**。合成层只做搬运和叠加，不做重编码。

---

## 2. 进程模型

| 进程 | 数量 | 职责 |
|---|---|---|
| `python3 -m switcher` | 1 | 合成、叠加、HTTP 服务、调度 |
| ffmpeg 解码 | 8 | 每路一个，输出 `rawvideo bgr24` 到管道 |
| ffmpeg 编码 | 1 | 合成帧 + 混音音频 → FLV |
| ffmpeg 推流/录制/监听 | 0–N | 从 relay 订阅 `-c copy`，按需启停 |

子进程由 `source.py` 的 `_popen()` 统一拉起，带重连退避；主进程退出时靠 systemd 的 `KillMode=mixed` 一并回收。

---

## 3. 模块职责

| 文件 | 行数量级 | 职责 |
|---|---|---|
| `__main__.py` | 数十行 | 解析参数、读配置、装配各模块、启动 HTTP 服务 |
| `engine.py` | 40 KB | 核心状态机：当前 PGM/PVW、转场进度、FTB、8 路帧缓存、混音、时钟、对外状态字典 |
| `source.py` | 27 KB | 单路信号的 FFmpeg 参数拼装、管道读取、帧率控制、断流重连、VTR 预载缓存 |
| `overlay.py` | 17 KB | Pillow 绘制：9 个字幕槽、台标、全屏图、时间码、NO SIGNAL 占位 |
| `output.py` | 26 KB | 编码进程、`FlvRelay`、三路推流、录制与转封装、PGM 音频转 MP3、码流监测 |
| `monitor.py` | 4 KB | 多画面 MJPEG 分帧服务 |
| `server.py` | 51 KB | HTTP 服务、Basic 认证、约 40 个 REST 接口、静态文件、上传（含扫码） |
| `ui/index.html` | 114 KB | 单文件前端，无构建步骤，直接由浏览器加载 |

前端是**单文件、零依赖、零构建**：改完覆盖上去刷新就生效，不需要 npm，也不需要重启后端。

---

## 4. 视频链路

### 4.1 采集

| 信号 | FFmpeg 输入 | 缩放 |
|---|---|---|
| SDI1–4 | `-f v4l2 -input_format yuyv422 -video_size 1920x1080 -framerate 25 -i /dev/videoN` | 缩到 1280×720 |
| VTR1/2 | `-i media/xxx.mp4`（预载到 `/dev/shm`） | 缩到 1280×720 |
| NET1/2 | `-i rtsp://... / http://...m3u8` | 缩到 1280×720 |

统一输出 `-pix_fmt bgr24 -f rawvideo`，一帧 1280×720×3 = 2.76 MB，25fps 下每秒约 69 MB 走管道（本机内存拷贝，不走网络）。

### 4.2 合成

`engine.py` 起一个 25fps 定时器，每次合成：

1. 从每路队列里**只取最新一帧**，丢弃积压（旧帧不排队，所以单路抖动不会累积成延迟）
2. 按 PGM/PVW 与转场进度选择画面，做 MIX/DIP/WIPE
3. 调 `overlay.py` 叠加字幕、台标、全屏图、时钟
4. FTB 时整帧压黑
5. 结果交给 `output.py`

### 4.3 输出

编码参数：x264 `veryfast` / `4000k` / GOP 2 秒 / 1280×720@25 + AAC 48 kHz 立体声 → **FLV**。

FLV 进本机 `FlvRelay`（一个内存环形缓冲 + HTTP-FLV 分发器），然后所有下游都是它的**订阅者**：

| 订阅者 | 取流方式 |
|---|---|
| 网页 PGM 预览 | `/stream/pgm.mjpg`（MJPEG，另走一条轻量路径） |
| 推流 1/2/3 | `-c copy` 转封装到 rtmp / srt / rtsp |
| 录制 | `-c copy` 落 TS，停机转封装 MP4 |
| PGM 音频监听 | 单独的 MP3 编码 |
| 码流监测 | `-c copy` 出两条 HTTP-FLV（`/live/pgm.flv`、`/live/pgm_low.flv`） |

**为什么要 relay**：原来是 tee 到 RTMP，多路推流就得重复编码。改成 relay 后编码只做一次，推几路、录不录、有没有人看，对编码负载都没有影响。

---

## 5. 音频链路

音频不走管道（同进程开两个管道在部分平台会死锁），统一走本机 TCP：

```
采集卡 PCM / 文件音轨 / 网络流音轨
        │  ffmpeg -f s16le → tcp://127.0.0.1:<port>
        ▼
   engine 内的 AudioTap（每路一个环形缓冲）
        ▼
   混音器：10 路 × 推子(trim) × 开关(mute) × 跟随PGM 逻辑
        ▼
   ├─ AAC 48k 立体声 → 编码 FFmpeg → 节目音轨（本机 TCP，两端缓冲各 32KB）
   └─ PCM s16le 原样下发 → /stream/pgm.pcm → 浏览器 WebAudio 边收边播（起播约 60ms）
      （/stream/pgm.mp3 兼容保留，走 MP3 编码，延迟大，不用于判断同步）
```

10 路固定顺序：`USB 声卡 / SDI1–4 / VTR1–2 / NET1–2 / 本地文件`。

「跟随 PGM」开启时，只有 PGM 那一路参与混音，其他路强制静音；关闭时全部静音，由操作员手动开关。开机默认只开第 1 路（声卡）。

---

## 6. HTTP 接口

认证：整站 HTTP Basic（`admin` / 自设密码）。另外有一个固定 token，用于 `/live/` 和上传路径免密访问（给第三方播放器、手机扫码上传用）。

| 分类 | 路径 |
|---|---|
| 状态 | `GET /api/state`、`GET /api/auth_info`、`GET /api/audio_devs` |
| 切换 | `POST /api/pvw`、`/api/auto`、`/api/transition`、`/api/ftb`、`/api/key` |
| 字幕 | `POST /api/layer`、`/api/layers_all`、`/api/l3`、`/api/subtitle` |
| 播放 | `POST /api/vtr`、`/api/vtr_file`、`/api/source_input` |
| 音频 | `POST /api/gain`、`/api/mute`、`/api/afile`、`/api/linein`、`/api/audio` |
| 推流 | `POST /api/rtmp`、`/api/push`、`/api/monitor` |
| 录制 | `POST /api/record`、`/api/recording_delete`、`GET /api/recordings` |
| 维护 | `POST /api/maintain`、`/api/reconnect`、`/api/auth_pass`、`/api/asset_delete` |
| 素材 | `GET /api/uploads`、`/api/audios`、`/api/videos`、`/api/assets_all`；`POST /api/upload`、`/api/upload_audio`、`/api/upload_video` |
| 媒体 | `/stream/pgm.mjpg`、`/stream/pvw.mjpg`、`/stream/mv.mjpg`、`/stream/pgm.pcm`、`/stream/pgm.mp3`、`/live/pgm.flv`、`/live/pgm_low.flv`、`/qr.png` |

`/qr.png` 是**服务器本地**调 `qrencode` 生成的（不调任何外部接口，断网可用），内容就是服务器自己的局域网地址，手机扫码直连。

---

## 7. 负载预算（现场实测，i5-2400 / 4 核）

| 项目 | CPU |
|---|---|
| Python 合成（含叠加） | 0.82 核（其中 MJPEG 预览线程约 27%） |
| x264 720p25 4000k veryfast | 0.67 核 |
| 4 路 SDI 解码 + 缩放 | 0.93 核 |
| 网络 1（RTSP） | 0.42 核 |
| 网络 2（HLS） | 0.18 核 |
| 采集卡厂商驱动内核线程 | 0.60 核 |
| 码流监测（开时） | 0.15 核 |
| **合计** | **≈ 3.8 核 / 4 核** |

`load average` 常在 20 附近，这是多进程阻塞态造成的，不代表 20 倍过载；判断是否饱和看 `vmstat` 的 `us + sy`（现场 68–75% + 25%）。

想降负载，性价比排序：

1. 关掉不用的码流监测弹层（−0.15 核）
2. 把 `stream.fps` 从 8 降到 5、`stream.pgm_width` 从 854 降到 640（省 MJPEG 那 0.2 核）
3. 采集端从 1080p 降到 720p（省约 0.3 核，画面质量略降）
4. 编码 `preset` 从 `veryfast` 改 `superfast`、bitrate 降到 3200k（省约 0.15 核）

---

## 8. 关键约束

- **没有 GPU 编码**：Sandy Bridge 核显不支持 H.264 硬编，全软编，所以 CPU 是硬瓶颈。
- **不用 OpenCV**：只用 numpy + Pillow，避免引入编译依赖；换机器 `apt install` 三个包就能跑。
- **单进程合成**：Python GIL 下合成线程是串行的，8 路 25fps 已接近单线程上限，再加路数要拆多进程。
- **录制与推流 `-c copy`**：不重编码，所以开几路都不涨 CPU，只涨带宽和磁盘 IO。