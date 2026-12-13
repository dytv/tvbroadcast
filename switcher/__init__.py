"""四机位电视直播导播系统 —— 纯软件导播台原型。

架构：采集卡/网络流 -> FFmpeg 解码(rawvideo/PCM) -> Python 帧引擎合成 ->
      FFmpeg 编码(MPEG-TS/RTMP) -> 录制与推流；浏览器经局域网做导播操作。
"""

__version__ = "1.0.0"