# 八路直播导播系统

**当前版本：v1.1.0（2026-12-16 定版 · 音视频同步定稿）**

纯软件导播台。4 路 SDI 采集 + 2 路本地视频 + 2 路网络流，共 8 路信号切换；带字幕/台标/全屏图包装、10 路音频调音台、三路推流、本地录制与回放。导播在局域网浏览器里点点鼠标就完成全部操作，控制端不装任何客户端。

![主界面](docs/screenshots/ui-overview.png)

- 一种部署：一台 Ubuntu 主机 + 浏览器，没有专用硬件，不用装客户端
- 一块采集卡：4 路 SDI 走标准 V4L2，其余信号全是软件处理
- 断网可用：二维码、字幕、素材管理全部本地生成，不依赖互联网

作者：东营市融媒体中心　刘亮田。

---

## 功能

| 模块 | 能力 |
|---|---|
| 信号 | SDI×4（采集卡 `/dev/video0/2/4/6`）、视频1/视频2（本地/上传/扫码）、网络1/2（RTSP/RTMP/HLS/SRT） |
| 切换 | PVW/PGM 双窗口，CUT / MIX / DIP / WIPE 四种转场，时长可调，AUTO，FTB |
| 多画面 | 8 格，单击预监、双击直切，键盘 1–8 / 空格 / A / B |
| 字幕包装 | 9 个槽位（左上·右上·台标 / 左下·右下·全屏1 / 中上·中下·全屏2），每槽独立开关、属性、上下微调；台标与全屏为图片槽 |
| 音频 | 10 路调音台（USB 声卡 + SDI1–4 + VTR1/2 + NET1/2 + 本地文件），每路推子与开关，跟随 PGM，PGM 监听（PCM 直连，约 60ms 起播） |
| 音量监视 | PGM 左右声道三色音量柱（绿/黄/红 EBU 色阶）带 dB 刻度 |
| 推流 | 三路独立开关，RTMP / SRT / RTSP 按地址自动选封装，`-c copy` 直通 |
| 码流监测 | 弹层预览 + 两条 HTTP-FLV 地址（高清/低码），关掉即断流 |
| 录制 | 手动开始/停止，TS 落盘、停机无损转 MP4，回放可在线播/下载/删除 |
| 素材 | 图片/音频/视频三个服务器目录，本机上传或手机扫码上传，维护面板批量管理 |
| 运维 | 整站登录、改密码、状态总览、重启服务、重连信号、CPU/内存占用、内置帮助 |

---

## 文档

| 文档 | 内容 |
|---|---|
| [docs/INSTALL.md](docs/INSTALL.md) | **安装、迁移、重装、升级、卸载**（换机器照这个做） |
| [docs/OPERATION.md](docs/OPERATION.md) | 操作手册：从登录到收播的完整流程 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 技术架构、进程模型、音频链路、接口清单、负载预算 |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | 故障排查：黑屏、没声、卡顿、推流失败、忘记密码 |
| [docs/CHANGELOG.md](docs/CHANGELOG.md) | 更新记录 |

---

## 快速开始

Ubuntu 22.04 / 24.04 / 26.04，root 权限：

```bash
sudo apt update
sudo apt install -y ffmpeg python3 python3-numpy python3-pil qrencode \
                    fonts-noto-cjk alsa-utils v4l-utils

git clone https://github.com/dytv/tvbroadcast.git ~/switcher-src
cd ~/switcher-src && git checkout v1.1.0      # 锁定定版，避免拉到开发中的提交
sudo bash install.sh          # 默认装到 /home/<你>/switcher
```

然后浏览器打开 `http://<服务器IP>:8765`，默认账号 `admin` / `admin888`，登录后立刻在【维护】里改密码。

采集卡驱动（厂家的 V4L2 驱动）需要单独安装，见 [docs/INSTALL.md](docs/INSTALL.md) 第 3 节。没有采集卡也能跑其余功能。

> **浏览器要求：Chrome / Edge / 新版 Firefox。禁止使用 360 安全浏览器**——老内核不支持 CSS `min()` 与 `clip-path`，PGM 左侧音量柱会被裁掉。

---

## 目录结构

```
switcher/                 程序本体（Python，numpy + Pillow，无 OpenCV）
├── __main__.py           入口
├── engine.py             合成引擎：取帧、切换、转场、混音、状态
├── source.py             8 路解码进程管理与重连
├── output.py             编码、FlvRelay、推流、录制、PGM 监听
├── overlay.py            字幕/台标/全屏图/时钟绘制
├── monitor.py            多画面 MJPEG
├── server.py             HTTP 服务 + 40 余个 REST 接口
└── ui/index.html         单文件前端（无构建、无依赖）
tools/                    运维脚本：deploy / ssh / snap / selftest / make_diagram
deploy/switcher.service   systemd 单元
docs/                     安装、操作、架构、排障文档与截图
config.example.json       配置模板（config.json 不进版本库）
install.sh                一键安装脚本
```

运行期目录（不进版本库，位于部署目录）：`config.json`、`assets/{uploads,audio,video}`、`media/`、`recordings/`。

---

## 技术要点

- **每路一个进程**：8 个 FFmpeg 各自解码成 `rawvideo bgr24`，Python 只取每路最新一帧，积压直接丢，单路抖动不会累积成延迟，也不会拖垮其他路。
- **只编码一次**：合成帧 + 混音音频 → x264+AAC → FLV → 本地 `FlvRelay`。推流、录制、PGM 监听、码流监测都是 relay 的独立订阅，全部 `-c copy`，所以开几路都不涨 CPU。
- **音频走本机 TCP**：Python 起服务端，FFmpeg 主动连上来送 PCM，避免双管道死锁。
- **纯软件编码**：现场 i5-2400 无可用硬件编码单元，720p25 是这台机器的上限。

详细链路、进程模型、接口清单和负载分解见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

---

## 实测环境

| 项 | 值 |
|---|---|
| 系统 | Ubuntu 26.04.1 LTS，内核 7.0.0-44 |
| 运行环境 | Python 3.14.4，FFmpeg 8.0.1，numpy 2.3.5，Pillow 12.1.1 |
| 硬件 | i5-2400（4 核 4 线程）/ 7 GB / PL330B 四通道 SDI 卡 |
| 输出 | 1280×720@25，H.264 4000k + AAC 48k 立体声 |
| 负载 | 约 3.8 核 / 4 核（含 4 路 1080p 解码、x264 编码、2 路网络源） |
| 延迟 | PGM 端到端 150–250 ms |

8 路稳定 25fps，出帧超时率约 0.3%。

---

## 已知限制

- 不能用 360 安全浏览器（原因见排障文档第 6 节）。
- 输出不能上 1080p：这台 4 核机器需 5.5 核以上。
- 采集卡驱动与内核版本绑定，升级内核前需 `apt-mark hold linux-image-generic`。
- 单机单实例，无热备；播出安全靠每路独立进程 + 无损 TS 录制，不靠冗余。
- 程序不依赖外网；但推流、网络信号源本身当然需要网络。

---

## 备份与恢复

三处存档，任选其一都能把系统还原回来：

| 位置 | 内容 | 用途 |
|---|---|---|
| GitHub 本仓库（tag `v1.1.0` + Release 的 `switcher-v1.1.0-src.tar.gz`） | 代码、文档、配置模板、一键安装脚本 | 新装、换机、审阅 |
| 现场服务器 `/home/dytv/backups/switcher-full-v1.1.0-<日期>.tar.gz` | 运行目录全量：代码 + `config.json` + 素材 + 录制 | 误删/硬盘故障后原地恢复 |
| 现场服务器 `/home/dytv/backups/switcher-v1.1.0-src.tar.gz` | 纯源码包（4 MB，可拷 U 盘） | 断网新机器安装 |

完整步骤：**新装**见 [docs/INSTALL.md](docs/INSTALL.md) 第 1–8 节，**换机/重装/从备份恢复**见第 9 节，
恢复后的 30 秒自检命令也写在第 9.6 节。

---

## 许可

版权所有 © 2026 东营市融媒体中心。内部播出使用自由，外部使用请联系作者取得许可，详见 [LICENSE](LICENSE)。

作者：刘亮田　135054666316　dytv@163.com　山东省东营市