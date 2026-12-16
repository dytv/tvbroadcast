# 故障排查

按现象查。每条都给「先看什么 → 大概率原因 → 怎么修」。

先记住三条万能命令：

```bash
systemctl status switcher            # 服务活着吗
journalctl -u switcher -n 100 --no-pager   # 最近日志
ps -ef | grep ffmpeg | wc -l         # 解码进程数，正常 8~10
```

---

## 1. 打不开网页 / 登录不了

| 检查 | 命令 / 做法 |
|---|---|
| 服务是否在跑 | `systemctl status switcher` |
| 端口是否监听 | `ss -lntp \| grep 8765` |
| 是不是本机通、别的机器不通 | 本机 `curl -I http://127.0.0.1:8765`；别的机器通不了查防火墙 `sudo ufw status` |
| 密码忘了 | 见第 9 节 |

服务起不来看日志，常见三种：

- `No module named numpy` / `No module named PIL` → `sudo apt install python3-numpy python3-pil`
- `Address already in use` → 有手动跑的实例占着端口：`ps -ef | grep "m switcher"`，杀掉多余的
- `Permission denied: '/dev/video0'` → 运行用户不在 `video` 组：`sudo usermod -aG video,audio dytv`，重启会话

---

## 2. 某一路黑屏 / NO SIGNAL

1. 看维护 → 状态总览，该路是「断流」还是「无帧」。
2. **SDI 路**：
   ```bash
   v4l2-ctl -d /dev/video0 --all | head -20
   ```
   设备不存在 → 驱动没加载（`lsmod | grep LXV4L2D`）或卡没插好/内核升级后驱动失效。
3. **网络路**：直接命令行验证源是否活着
   ```bash
   ffprobe -v error -show_entries stream=codec_name,width,height -of csv rtsp://...
   ```
   源不通就是上游问题，与本系统无关。
4. 单路卡住但进程还在 → 点【重连全部】，或重启服务。
5. 设备号漂移（拔插后 `/dev/videoN` 变了）→ 见 INSTALL.md 5.3 的 udev 固定命名。

---

## 3. 有画面但很卡 / 掉帧 / 网页预览一顿一顿

- 先看真实负载：`vmstat 1 5`，看 `us + sy`。接近 100% 就是 CPU 打满了。
- `top -b -n1 | head -20` 看是不是有残留探测进程（历史上出现过 `/tmp/probe` 之类死循环、卡在某个 `/dev/videoN` 的 `ffmpeg -frames:v 1`）。杀掉即可。
- `ps -ef | grep ffmpeg` 数一数进程数，多出来的就是残留：`pkill -f "ffmpeg.*video1"` 之类精确杀。
- 想降负载的四个开关见 ARCHITECTURE.md 第 7 节，性价比从高到低。
- 注意：**这台 i5-2400 的余量很小**，同时开码流监测弹层 + 多路推流 + 录制时会明显吃紧，非必要时把监测弹层关掉。

---

## 4. 没有声音

按链路一段段查：

| 段 | 检查 |
|---|---|
| 声源 | USB 声卡那一路：`arecord -l` 看设备号，和 `config.json` 的 `audio.usb_device` 是否一致 |
| 采集 | SDI 随路音频：`arecord -D hw:1,0 -d 2 -f S16_LE /tmp/t.wav && aplay /tmp/t.wav` |
| 调音台 | 该路推子是否为 0、开关是否静音；「跟随 PGM」是否和预期相反（开了只出 PGM 那一路） |
| 输出 | 录制文件里有没有声：`ffprobe recordings/xxx.mp4` 看有没有 audio stream |
| 控制端 | 见下一条 |

历史上最容易踩的坑：**「跟随 PGM」开着但 PGM 那一路本身是静音的**，就会全场无声。要么把该路开关打开，要么关掉跟随、手动开声。

---

## 5. 控制端听不到 PGM 声音

1. PGM 画面左下角点「监听 PGM」，看按钮是否处于开启态。
2. 浏览器是否把该站点静音了（地址栏小喇叭图标），系统音量是否静音。
3. 验证服务器端（v1.1.0 起监听走 PCM 直连，约 60ms 起播）：
   ```bash
   timeout 3 curl -s -o /tmp/p.pcm 'http://127.0.0.1:8765/stream/pgm.pcm?t=<token>'
   ls -l /tmp/p.pcm          # 3 秒应收到约 57 万字节（192000 字节/秒）
   ```
   有字节但听不到 → 浏览器端问题（音量/静音/权限）；0 字节 → 混音或引擎没在跑，看 `journalctl -u switcher`。
4. 老版本兼容：`/stream/pgm.mp3` 仍然保留，但**延迟大**，不要用它判断同步。

---

## 5.1 切换信号后画面切了、声音要好几秒才跟上

> v1.1.0 已修复，若在老版本或自行改过参数时遇到，按下面定位。

根因是"旧声音被缓冲囤住了"，不是混音逻辑错。逐段核对缓冲是否被放大：

| 环节 | 正确值（v1.1.0） | 检查命令 |
|---|---|---|
| 混音 → 编码器 TCP | 两端各 32KB | `ss -tni \| grep -A0 <音频端口>` 看 Send-Q / Recv-Q 应恒为 0 |
| 编码器接收参数 | `?recv_buffer_size=32768` | `ps -ef \| grep s16le` 看地址后缀 |
| 本地音频队列 | 5 块（200ms） | `output.py` 里 `AudioFeed.q = Queue(maxsize=5)` |
| 单路采集队列 | 8 块（320ms） | `source.py` 里 `Queue(maxsize=8)` |
| 送帧节奏 | 严格 25 帧/秒 | `engine.py` 的 `_emit_paced` |

若 `ss` 里看到 Send-Q 是几十万字节，说明编码器吃不动（CPU 满载），先把非必要预览、
多余推流关掉，再 `systemctl restart switcher`。

---

## 6. PGM 左侧音量柱看不到（尤其 360 浏览器）

**首选解法：换 Chrome / Edge。** 这不是 bug，是浏览器内核太老：

- 音量柱区用了 `max-width: min(calc(32vh*16/9), calc(100% - 124px))` 这类现代 CSS。老内核不认识 `min()`，整条声明被丢弃 → 画面撑满 → 左侧 45 px 的表被挤出可视区裁掉。
- 起表高度用 `clip-path: inset()`，IE 内核直接忽略。

所以帮助面板顶部写死了红字：**禁止使用 360 安全浏览器**。

其它浏览器上出现同类现象，按 `Ctrl + 0` 复位缩放，或用 `F12 → 设备工具栏` 确认没开移动模拟。

---

## 7. 推流失败

| 现象 | 原因 | 处理 |
|---|---|---|
| 开关打开但平台无流 | 地址或 stream key 错 | 用 `ffmpeg -i rtmp://... -f null -` 单独验证 |
| 报 `Connection refused` | 端口/服务端没监听 | 找平台确认端口 |
| SRT 卡在握手 | `mode` 方向写反 | 我们主动推，用 `mode=caller` |
| RTSP 推不出去 | 目标不是 RTSP 服务器 | 多数平台不收 RTSP，改 RTMP/SRT |
| 推上了但平台画面卡 | 上行带宽不够 | 4000k × 路数，算好总带宽 |

三路是独立的，一路失败不影响其他两路。

---

## 8. 录制相关

| 现象 | 说明 |
|---|---|
| 找不到录制文件 | 确认点过【开始录制】；`auto_record` 现场设为 `false`，开机不自动录 |
| 有 `.ts` 没有 `.mp4` | 正常，停止录制时才转封装；服务被强杀会留 TS，可手动 `ffmpeg -i x.ts -c copy x.mp4` |
| 文件大小异常 | 4 Mbps ≈ 1.8 GB/小时，明显偏小说明中途断过 |
| 磁盘满 | `df -h`；老录像在【录制回放】里删，或直接删 `recordings/` |

断电也不会毁 TS 文件，这是当初选 TS 的原因。

---

## 9. 忘记密码 / 改密码后登不进去

停服务 → 删掉 `config.json` 里的 `auth` 整段 → 起服务，会自动重建默认账号：

```bash
sudo systemctl stop switcher
python3 - <<'EOF'
import json, pathlib
p = pathlib.Path.home()/"switcher/config.json"
d = json.loads(p.read_text())
d.pop("auth", None)
p.write_text(json.dumps(d, ensure_ascii=False, indent=2))
EOF
sudo systemctl start switcher
# 用 admin / admin888 登录，登录后立刻在【维护】里改
```

注意：删 `auth` 会同时换掉访问 token，`/live/` 地址里的 token 需要重新看（维护 → 状态总览）。

---

## 10. 手机扫码上传打不开

- 手机和服务器必须**在同一局域网**，且服务器 8765 端口没被防火墙拦。
- 扫码得到的是服务器自己的局域网 IP。如果服务器有多张网卡（有线 + 无线），二维码可能取了手机不通的那张，这种情况直接让手机浏览器输入服务器可达的那个 IP + `:8765`。
- 二维码是服务器本地调 `qrencode` 生成的，**不需要外网**，断网也能用。
- 点扫码只弹出一个空白框或 500 → 服务器缺 `qrencode`：`sudo apt install qrencode`，然后重启服务。
- 手机打开后如果提示要登录，用同一套账号密码。

---

## 11. 字幕/台标不显示

- 每个槽位是**独立开关**，先确认该槽按钮是亮的，不是别的槽。
- 中文字变方块 → 字体缺：`sudo apt install fonts-noto-cjk`。
- 台标位置不对 → 齿轮里改 `dx` / `dy`；台标用 `custom` 尺寸模式，超大图会撑满，先在图片管理里裁好。
- 上传了图但列表里没有 → 看 `/api/uploads` 是否返回，或直接 `ls assets/uploads`。

---

## 12. 服务反复重启

```bash
journalctl -u switcher -n 200 --no-pager | grep -iE 'error|traceback'
```

常见原因：

- 端口被占（手动实例没退）
- 采集卡被别的进程占用（`fuser -v /dev/video0`）
- 配置 JSON 语法错误（`python3 -c "import json;json.load(open('config.json'))"` 验证）
- 内存不足被 OOM kill（`dmesg | grep -i oom`）

重启策略是 `Restart=always` + `RestartSec=3`，所以偶发崩溃会自愈，但每 3 秒一次说明有硬故障。

---

## 13. 回滚

出问题想退回上一个版本：

```bash
cd ~/switcher
sudo systemctl stop switcher
mv switcher switcher.bad.$(date +%F-%H%M)
cp -r switcher.bak.<日期> switcher     # 或从一个干净的 git 版本重新 cp
sudo systemctl start switcher
```

前端出问题但后端正常时更快：只把 `switcher/ui/index.html` 换回旧版，刷新页面即可，不用重启。