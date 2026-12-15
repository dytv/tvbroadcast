"""八路直播导播系统（LIVE SWITCHER 8CH）

架构：8 路信号（4×SDI 采集 / 2×本地视频 / 2×网络流）→ FFmpeg 解码 (rawvideo/PCM)
      → Python 帧引擎合成与叠加 → x264+AAC 编码 FLV → FlvRelay 分发
      → 本地录制 / 三路推流 / 多画面与 PGM 预览 / PGM 音频监听。
      浏览器经局域网完成全部导播操作，控制端无需安装任何客户端。
"""

__version__ = "1.0.1"