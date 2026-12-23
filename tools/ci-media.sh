#!/usr/bin/env bash
set -euo pipefail
root=$(mktemp -d)
trap 'rm -rf -- "$root"' EXIT
cp -r switcher tools config.demo.json "$root/"
cd "$root"
mkdir media
ffmpeg -nostdin -v error -f lavfi -i testsrc2=size=480x270:rate=15 \
  -f lavfi -i sine=frequency=660:sample_rate=48000 -t 30 -c:v libx264 \
  -preset ultrafast -threads 2 -c:a aac media/vtr1.mp4
cp media/vtr{1,2}.mp4
python - <<'PY'
import json
from pathlib import Path
from PIL import Image
Path("assets").mkdir()
Image.new("RGBA", (48, 24), "red").save("assets/logo.png")
cfg = json.loads(Path("config.demo.json").read_text())
if len(cfg["sources"]) != 8 or cfg["output"].get("rtmp"):
    raise ValueError("Expected eight demo inputs and no push target")
for src in cfg["sources"]:
    if src["input_type"] == "lavfi":
        src["input"] = src["input"].replace("1280x720", "480x270").replace("rate=25", "rate=15")
    elif src["input_type"] != "file" or src["input"] not in ("media/vtr1.mp4", "media/vtr2.mp4"):
        raise ValueError("Expected synthetic demo inputs")
cfg["video"].update(width=480, height=270, fps=15, preset="ultrafast", bitrate="900k")
cfg["stream"].update(pgm_width=480, pvw_width=320, mv_width=640)
Path("ci.json").write_text(json.dumps(cfg))
PY
timeout -k 10s 120s python -u tools/selftest.py --config ci.json