# 安装、迁移与重装手册

> 适用于 **v1.1.0 定版**（2026-12-16）。文中命令里的版本号换成你手头的版本即可。

本文写给两种人：**第一次在新机器上装这套系统的人**，和**系统坏了要重装/换机的人**。
按顺序做，第 1–8 节是全新安装，第 9–10 节是迁移、备份恢复和升级。

- 适用系统：Ubuntu 22.04 / 24.04 / 26.04（现场实测 26.04.1 LTS），Debian 12+ 亦可
- 实际验证过的环境：Ubuntu 26.04.1 LTS，内核 7.0.0-44，Python 3.14.4，FFmpeg 8.0.1，numpy 2.3.5，Pillow 12.1.1
- 程序**不依赖 OpenCV**，也不依赖任何需要编译的 Python 包，全部用 apt 包即可

---

## 1. 硬件要求

| 项目 | 最低 | 现场在用 | 说明 |
|---|---|---|---|
| CPU | 4 核 | i5-2400（4 核 4 线程，2011 年） | 8 路 720p25 合成 + x264 编码约吃 4 核，CPU 是唯一瓶颈 |
| 内存 | 4 GB | 7 GB | VTR 预载缓存走 `/dev/shm`，建议 ≥ 4 GB |
| 硬盘 | 20 GB 可用 | 95 GB（剩 57 GB） | 录制 4 Mbps ≈ 1.8 GB/小时 |
| 采集卡 | — | PL330B 四通道 SDI 卡（QP0203 芯片） | 提供 4 路 SDI 输入，对应 `/dev/video0/2/4/6` |
| 声卡 | — | 主板内置 + USB 声卡 | USB 声卡接现场调音台输出，作为调音台第 1 路 |
| 显卡 | 不需要 | 核显即可 | 编码是纯软件 x264，不用 GPU 硬编（Sandy Bridge 核显也不支持 H.264 硬编） |

> 如果要在 1080p50 输出，这台 i5-2400 不够（实测估算需 5.5–5.9 核）。720p25 是这台机器的合理上限。

---

## 2. 安装系统依赖

```bash
sudo apt update
sudo apt install -y --no-install-recommends \
  ffmpeg python3 python3-numpy python3-pil qrencode \
  fonts-noto-cjk fonts-wqy-zenhei alsa-utils v4l-utils
```

| 包 | 用途 | 缺了会怎样 |
|---|---|---|
| `ffmpeg` | 所有解码/编码/推流/录制 | 起不来，NO SIGNAL 全屏 |
| `python3` | 运行环境（≥ 3.10） | — |
| `python3-numpy` | 帧合成 | 启动即报 `No module named numpy` |
| `python3-pil` | 字幕/台标/时钟绘制 | 启动即报 `No module named PIL` |
| `qrencode` | 手机扫码上传的二维码 | 点扫码只报 500 `qrencode missing`，其他功能正常 |
| `fonts-noto-cjk` | 中文字幕字体（首选） | 字幕方块，中文变豆腐块 |
| `fonts-wqy-zenhei` | 中文字体备选 | 同上 |
| `alsa-utils` | `arecord -l` 查声卡 | 调音台 USB 那路找不到设备 |
| `v4l-utils` | `v4l2-ctl` 查采集卡 | 排查采集卡时没工具 |

> 二维码是服务器本地调 `qrencode` 画出来的，不走任何外部网络接口，断网也能用。

如果发行版没有 numpy/Pillow 的 apt 包，可用 pip 代替（Ubuntu 24.04+ 需要 `--break-system-packages`）：

```bash
sudo apt install -y python3-pip
pip3 install --break-system-packages -r requirements.txt
```

字体缺了也可以手动指定：在 `config.json` 的 `graphics` 里加 `"font_bold": "/路径/某字体.ttc"`、`"font_regular": "..."`。程序内置的查找顺序是 Noto CJK → 文泉驿 → Windows 字体，一般不用管。

---

## 3. 采集卡驱动（4 路 SDI 必需）

这套程序只调用标准 V4L2 接口，采集卡驱动由**卡厂提供**，不在本仓库里（驱动是闭源二进制 `.ko`，且与内核版本绑定）。

现场在用的驱动模块名是 `LXV4L2D_QP0203`，装好后：

```bash
lsmod | grep -i lxv            # 应看到 LXV4L2D_QP0203
ls /dev/video*                 # 应看到 video0~video7（4 个通道 × 2 个节点）
v4l2-ctl -d /dev/video0 --list-formats-ext   # 确认支持 YUYV 1920x1080@25
```

要点：

1. **只用偶数节点**（`/dev/video0/2/4/6`）。每个通道的奇数节点是卡内 H.264 编码输出，格式兼容性差、切换会花屏，程序不用它。
2. 驱动带音频，注册为 ALSA 声卡，对应 `hw:1,0` ~ `hw:4,0`（`arecord -l` 里能看到 4 张卡）。
3. 驱动与内核版本强绑定。**升级内核后驱动会失效**，必须用厂家的 dkms 包重编，或者先不要升级内核（建议 `sudo apt-mark hold linux-image-generic`）。
4. `v4l2loopback`（虚拟摄像头）不是本系统需要的，是别的用途装的，可以不管。

没有采集卡也能跑：把 `config.json` 里 SDI1–SDI4 四路删掉或改成别的源，程序会显示 NO SIGNAL，其余功能（视频播放、网络流、字幕、推流、录制）照常。

---

## 4. 部署程序

### 方式 A：一键脚本（推荐）

```bash
# 把项目目录放到机器上（git clone 或解压 zip 都行），进入目录
sudo bash install.sh
# 指定安装目录：sudo bash install.sh /opt/switcher
```

脚本做四件事：装依赖 → 建 `assets/{uploads,audio,video}`、`media`、`recordings` 目录 → 拷 `switcher/` 并生成 `config.json` → 装 systemd 服务并启动。

### 方式 B：手工部署

```bash
# 1. 目录结构（必须这个形状，程序按相对路径找素材）
mkdir -p ~/switcher/{assets/uploads,assets/audio,assets/video,media,recordings}
cd ~/switcher

# 2. 拷源码
git clone https://github.com/<你的账号>/<仓库名>.git src
cp -r src/switcher src/tools .
cp src/config.example.json config.json
cp src/deploy/switcher.service .

# 3. 调配置（端口、信号源地址）
nano config.json

# 4. 装服务
sudo cp switcher.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now switcher
```

目录说明：

```
~/switcher/
├── switcher/                 程序代码（Python 包）
│   ├── __main__.py           入口：python3 -m switcher
│   ├── engine.py             合成引擎：取帧、切换、转场、混音、状态
│   ├── source.py             8 路 FFmpeg 解码进程管理、重连
│   ├── output.py             编码输出、推流、录制、PGM 音频监听
│   ├── overlay.py            字幕/台标/全屏图/时钟绘制（Pillow）
│   ├── monitor.py            多画面 MJPEG 服务
│   ├── server.py             HTTP 服务 + API + 静态页面
│   └── ui/index.html         单文件前端（导播台全部界面）
├── tools/                    运维脚本（deploy.py / ssh.py / snap.py / selftest.py）
├── deploy/switcher.service   systemd 单元样例
├── config.json               运行配置（不在 git 里，机器相关）
├── assets/uploads/           字幕图片（台标、全屏图）上传目录
├── assets/audio/             本地音频素材
├── assets/video/             视频素材
├── media/                    VTR 播放用视频
└── recordings/               录制输出（TS + MP4）
```

> **代码和素材是分离的**：`config.json`、`assets/`、`media/`、`recordings/` 都不进版本库。换机器时只有 `switcher/`、`tools/` 需要从 git 拉，配置和素材单独拷。

---

## 5. 配置 `config.json`

```bash
cp config.example.json config.json
```

首次启动如果**没有 `auth` 段**，程序会自动写入默认账号 `admin` / 密码 `admin888` 和一个访问 token。登录后请立刻在【维护】→ 改密码 里换掉。

### 5.1 字段速查

| 段 | 字段 | 说明 |
|---|---|---|
| `server` | `host` / `port` | 监听地址与端口，默认 `0.0.0.0:8765` |
| `video` | `width` `height` `fps` | 输出规格，默认 1280×720@25 |
| | `bitrate` `preset` `gop_seconds` | x264 参数，默认 `4000k` / `veryfast` / 2 |
| `stream` | `fps` `pgm_width` `pvw_width` `mv_width` `jpeg_quality` | 网页预览的 MJPEG 规格，降低这个能明显降负载 |
| `audio` | `master` | 主音量 0–1 |
| | `follow_program` | 音频跟随 PGM（开：只有 PGM 那一路出声；关：全静音，手动开关各路） |
| | `trim[10]` | 10 路推子，0–1 |
| | `mute[10]` | 10 路开关，`true` 为静音 |
| | `usb_device` | USB 声卡设备名，`arecord -l` 里查，形如 `plughw:0,0` |
| | `file` | 本地音频文件播放那一路的文件路径 |
| `output` | `record_dir` | 录制目录，默认 `recordings` |
| | `auto_record` | 开机是否自动录制，现场设为 `false` |
| | `rtmps[3]` | 三路推流地址，支持 rtmp / srt / rtsp |
| | `push_on[3]` | 三路推流开关 |
| `graphics` | `clock` | 是否显示时钟 |
| `sources[8]` | `id` `group` `name` | 信号标识与界面显示名 |
| | `input_type` | `v4l2` / `file` / `rtsp` / `rtmp` / `http`（HLS）/ `srt` |
| | `device` / `size` / `framerate` | v4l2 专用：设备节点、采集分辨率、帧率 |
| | `input` | file/流专用：文件路径或流地址 |
| | `audio_device` | v4l2 专用：ALSA 设备，如 `hw:1,0` |
| | `audio` | 该路是否取音频 |
| `layers` | 9 个键 | `TL TR BL BR MC MT FS1 FS2 LOGO`，每个含 `on` `text` `color` `size` `font` `dx` `dy` `bg` `img` `fit`；`img` 非空的槽位是图片槽 |
| `auth` | `user` `salt` `hash` `token` | 登录凭据（自动生成，别手改） |
| `monitors` | `on` | 码流监测是否开启 |

### 5.2 信号源改地址

网络信号改 `sources` 里对应的 `input`：

```json
{ "id": "NET1", "group": "网络信号", "name": "网络 1",
  "input_type": "rtsp", "input": "rtsp://192.168.20.132:8554/vid1", "audio": true }
```

`input_type` 只是注释用，真正的封装由地址前缀决定（`rtsp://` / `rtmp://` / `http(s)://` 自动识别）。

### 5.3 采集卡设备号不对时

```bash
v4l2-ctl --list-devices      # 看每个通道对应哪个 /dev/videoN
arecord -l                   # 看每张卡对应哪个 hw:X,0
```

采集卡拔插后设备号可能变，建议在 `/etc/udev/rules.d/` 里做固定命名（`SUBSYSTEM=="video4linux", ATTR{index}=="0", SYMLINK+="sdi1"`），再把 `device` 改成 `/dev/sdi1`。

---

## 6. 以系统服务运行

`deploy/switcher.service`：

```ini
[Unit]
Description=八路直播导播台 (8-channel live switcher)
After=network.target sound.target
Wants=network.target

[Service]
Type=simple
User=dytv
WorkingDirectory=/home/dytv/switcher
ExecStart=/usr/bin/python3 -m switcher --no-browser
Restart=always
RestartSec=3
TimeoutStopSec=25
KillMode=mixed
Environment=PYTHONUNBUFFERED=1
Nice=-5

[Install]
WantedBy=multi-user.target
```

改 `User` / `WorkingDirectory` 为你的实际情况，然后：

```bash
sudo cp switcher.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now switcher
systemctl status switcher          # 看是否 active (running)
journalctl -u switcher -f          # 看实时日志
```

`Nice=-5` 是给画面合成让路，避免被别的进程抢占导致掉帧。`KillMode=mixed` + `TimeoutStopSec=25` 保证退出时 ffmpeg 子进程被一起收掉，不留僵尸进程。

**不要用 `python3 -m switcher` 手动前台跑在正式环境**——关掉终端进程就没了，且会和服务抢同一个端口。

---

## 7. 首次验证

1. 浏览器打开 `http://<服务器IP>:8765`，用 `admin` / `admin888` 登录。
2. 顶栏三个状态灯：`输出`（有帧）、`录制`（未开始）、`PGM`（当前源）。
3. 多画面 8 格应该逐个出图。SDI 通的话 4 格有画面；网络源要在 `config.json` 里填对地址。
4. 点某一路 → 预监（PVW），按空格或 `AUTO` → 切到 PGM。
5. 点【开始录制】录 10 秒再停，`ls -lh ~/switcher/recordings` 应有新文件。
6. 维护 → 状态总览，确认 CPU / 内存 / 8 路状态正常。

命令行旁证：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/      # 200
ss -lntp | grep 8765                                                  # 监听中
ps -ef | grep -c 'ffmpeg'                                             # 应有 8~10 个
```

---

## 8. 防火墙与端口

| 端口 | 用途 | 是否需要对外开放 |
|---|---|---|
| 8765/tcp | 导播台网页、PGM/PVW 预览、手机扫码上传、PGM 音频监听 | 局域网必须开 |
| 由你填的推流地址 | 推给平台/CDN | 出站，不需要入站规则 |

```bash
sudo ufw allow 8765/tcp
```

手机扫码上传走的是同一个 8765 端口（手机和服务器要在同一局域网），不需要额外放行端口。

---

## 9. 迁移到新机器 / 完整重装

### 9.1 备份旧机器（三条命令）

```bash
cd ~/switcher
tar czf ~/switcher-backup-$(date +%F).tar.gz \
    config.json assets media switcher tools deploy docs
# 录制文件单独打包（可能很大）
tar czf ~/recordings-$(date +%F).tar.gz recordings
```

### 9.2 新机器

```bash
# 1. 按第 2、3 节装依赖和采集卡驱动
# 2. 拿代码
git clone https://github.com/<你的账号>/<仓库名>.git ~/switcher-src
# 3. 拿数据（把旧机器的备份拷过来）
cd ~/switcher && tar xzf ~/switcher-backup-xxxx.tar.gz
# 4. 补依赖目录（如果备份里没带）
mkdir -p assets/{uploads,audio,video} media recordings
# 5. 改 config.json 里与硬件相关的项
#    - sources[].device / audio_device（新机器设备号可能不同）
#    - audio.usb_device
#    - output.rtmps（推流地址）
# 6. 装服务并启动（第 6 节）
```

### 9.3 只需重装程序（不丢配置和素材）

```bash
cd ~/switcher
sudo systemctl stop switcher
mv switcher switcher.bak.$(date +%F)     # 旧代码留一手
cp -r ~/switcher-src/switcher .
sudo systemctl start switcher
```

`config.json`、`assets/`、`recordings/` 都不在代码目录里，重装代码不会碰它们。

### 9.4 从本仓库的发布包安装（新机器最省事的做法）

GitHub 的 Releases 页面附 `switcher-v<版本>-src.tar.gz`（纯代码，无素材无配置）。当前定版 **v1.1.0**：

```bash
wget https://github.com/dytv/tvbroadcast/releases/download/v1.1.0/switcher-v1.1.0-src.tar.gz
mkdir -p ~/switcher-src && tar xzf switcher-v1.1.0-src.tar.gz -C ~/switcher-src
sudo bash ~/switcher-src/install.sh          # 默认装到 /home/<当前用户>/switcher
```

没有外网时，直接把服务器 `/home/dytv/backups/switcher-v1.1.0-src.tar.gz` 拷到 U 盘，

```powershell
scp dytv@192.168.20.102:/home/dytv/backups/switcher-v1.1.0-src.tar.gz .
```

同样 `tar xzf` 后跑 `install.sh`。

### 9.5 服务器端自备份（现场已配）

现场服务器 `/home/dytv/backups/` 里常备两份归档，命名规则固定为 `switcher-<类型>-v<版本>-<日期>.tar.gz`：

| 文件 | 内容 | 体积（v1.1.0） |
|---|---|---|
| `switcher-full-v1.1.0-20261216.tar.gz` | `~/switcher` 全量：代码 + `config.json` + `assets/` + `media/` + `recordings/` | 约 360 MB |
| `switcher-v1.1.0-src.tar.gz` | 纯源码发布包（switcher / tools / deploy / docs / install.sh / 配置模板） | 约 4.2 MB |
| `SHA256SUMS-v1.1.0` | 上面两个文件的校验值 | — |

重新做一份备份（改动上线后都建议做）：

```bash
cd ~
tar czf backups/switcher-full-v1.1.0-$(date +%Y%m%d).tar.gz \
    --exclude='switcher/__pycache__' --exclude='*.pyc' switcher
cp ~/switcher-src/dist/switcher-v1.1.0-src.tar.gz backups/
cd backups && sha256sum switcher-*v1.1.0* > SHA256SUMS-v1.1.0
```

从全量归档恢复（换机、误删、硬盘故障都用这个）：

```bash
sudo systemctl stop switcher
cd /home/dytv
mv switcher switcher.old.$(date +%F)                  # 先留旧目录，确认无误再删
tar xzf backups/switcher-full-v1.1.0-20261216.tar.gz  # 还原出 switcher/
ls switcher/{config.json,assets,recordings}           # 确认数据在
# 设备号/推流地址若与新机器不同，改 config.json
sudo systemctl start switcher
```

只想要代码不想带素材时，用 4 MB 的源码包：

```bash
mkdir -p ~/switcher-src && tar xzf backups/switcher-v1.1.0-src.tar.gz -C ~/switcher-src
sudo bash ~/switcher-src/install.sh
```

### 9.6 恢复后的 30 秒自检

```bash
systemctl is-active switcher                       # active
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/   # 200
ss -lntp | grep 8765                               # 监听中
ps -ef | grep -c '[f]fmpeg'                        # 8~10
journalctl -u switcher -n 30 --no-pager            # 无 Traceback / ImportError
```

浏览器再确认三件事：多画面 8 格逐个出图、切一次信号画面与声音同时切换、点【开始录制】10 秒后
`recordings/` 下有新文件。

---

## 10. 日常升级

改完代码后有两种上线方式：

### 10.1 只改前端（`ui/index.html`）

前端文件是每次请求现读的，**直接覆盖即生效，不用重启**：

```bash
scp switcher/ui/index.html dytv@192.168.20.102:~/switcher/switcher/ui/index.html
```

### 10.2 改后端（`.py`）

```bash
# 用仓库自带脚本（在开发机上）
python tools/deploy.py            # 按 FILES 白名单上传，不覆盖远端 config.json
python tools/ssh.py "echo <密码> | sudo -S systemctl restart switcher"
```

或手工：

```bash
scp -r switcher dytv@192.168.20.102:~/switcher/
ssh dytv@192.168.20.102 'sudo systemctl restart switcher && systemctl is-active switcher'
```

> `tools/deploy.py` 里有上传白名单（`FILES`）。新增 `.py` 文件必须加进白名单，否则远端会缺文件报 ImportError。
> `tools/remote.json` 存服务器地址和密码，**不要提交到 git**（`.gitignore` 已排除）。

---

## 11. 卸载

```bash
sudo systemctl disable --now switcher
sudo rm /etc/systemd/system/switcher.service
sudo systemctl daemon-reload
rm -rf ~/switcher        # 确认 recordings 里没有要留的节目再删
```

---

## 12. 已知限制

| 限制 | 原因 / 对策 |
|---|---|
| 不能用 360 安全浏览器 | 老内核不支持 CSS `min()`、`clip-path`，PGM 左侧音量柱会被裁掉。用 Chrome / Edge / 新版 Firefox |
| 输出不能到 1080p | 这台 i5-2400 只有 4 核，1080p25 需 5.5+ 核 |
| 采集卡驱动跟内核绑定 | 升级内核前先 `apt-mark hold linux-image-generic`，或用厂家 dkms 重编 |
| 单机部署 | 没有主备切换。服务器挂掉导播就断，建议配 UPS 和定期备份 |