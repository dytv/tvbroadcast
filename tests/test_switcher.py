import subprocess
import unittest
from pathlib import Path

from switcher.__main__ import load_config
from switcher.output import _push_args


class SwitcherTests(unittest.TestCase):
    def test_configurations(self):
        for path in ("config.demo.json", "config.example.json"):
            with self.subTest(path=path):
                cfg = load_config(path)
                self.assertEqual([s["id"] for s in cfg["sources"]],
                                 ["SDI1", "SDI2", "SDI3", "SDI4", "VTR1", "VTR2", "NET1", "NET2"])
                for key in ("width", "height", "fps"):
                    self.assertGreater(cfg["video"][key], 0)

    def test_protocol_muxers(self):
        for scheme, mux in (("rtmp", "flv"), ("rtmps", "flv"), ("http", "flv"),
                            ("srt", "mpegts"), ("udp", "mpegts"), ("rtsp", "rtsp")):
            with self.subTest(scheme=scheme):
                url = f"{scheme}://example.invalid/live"
                args = _push_args(url)
                self.assertEqual(args[args.index("-f") + 1], mux)
                self.assertEqual(args[-1], url)
                if scheme == "rtsp":
                    self.assertEqual(args[args.index("-rtsp_transport") + 1], "tcp")

    def test_console_javascript(self):
        page = Path("switcher/ui/index.html").read_text(encoding="utf-8")
        scripts = page.split("<script>")[1:]
        self.assertTrue(scripts)
        for script in scripts:
            code, end, _ = script.partition("</script>")
            self.assertTrue(end and code.strip())
            subprocess.run(["node", "--check", "-"], input=code, text=True, check=True)
