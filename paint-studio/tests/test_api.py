import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paintlab.api import build_server
from paintlab.backend import PaintBackend
from paintlab.station import BurnStation, SimulatedBurnDevice

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.backend = PaintBackend.create(root / "backend", 32, 16, 8)
        cls.station = BurnStation(root / "station", device=SimulatedBurnDevice())
        cls.backend.attach_station(cls.station)
        cls.server = build_server(cls.backend, host="127.0.0.1", port=0, web_dir=PROJECT_ROOT / "web")
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()

    def _call(self, method: str, path: str, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.headers.get("Content-Type"), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type"), exc.read()

    def test_health_and_static_viewer(self):
        status, ctype, body = self._call("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertIn(b"paintlab", body)
        status, ctype, body = self._call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"paintlab", body.lower())

    def test_canvas_stroke_burn_loss_recovery_and_export(self):
        status, _, body = self._call("PUT", "/api/canvas", {"width": 16, "height": 8, "block_size": 8})
        self.assertEqual(status, 201, body)

        status, _, body = self._call(
            "POST",
            "/api/strokes",
            {"id": "red", "rects": [[2, 2, 14, 6]], "color": [214, 39, 40], "opacity": 128},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(json.loads(body)["id"], "red")

        status, _, body = self._call("GET", "/api/blocks/0/0")
        self.assertEqual(status, 200)
        view = json.loads(body)
        self.assertFalse(view["burn_pending"])
        self.assertTrue(any(l.get("stroke_id") == "red" for l in view["layers"]))

        # 注入“成功但丢回执”：服务端构造一次性丢包链路
        status, _, body = self._call(
            "POST", "/api/blocks/0/0/burn", {"burn_id": "api-lost", "fault": "drop_success"}
        )
        self.assertEqual(status, 202, body)
        payload = json.loads(body)
        self.assertEqual(payload["attempt"]["outcome"], "response_lost")
        self.assertTrue(payload["block_view"]["burn_pending"])

        status, _, body = self._call("GET", "/api/blocks/0/0")
        self.assertTrue(json.loads(body)["burn_pending"])

        # 重启语义在单进程内由 /api/recover 对账完成（等价于重启后对账）
        status, _, body = self._call("POST", "/api/recover", {})
        self.assertEqual(status, 200, body)
        items = json.loads(body)["items"]
        self.assertEqual(items[0]["outcome"], "confirmed_from_station")

        status, _, body = self._call("GET", "/api/blocks/0/0")
        view = json.loads(body)
        self.assertEqual(view["confirmed_base"]["burn_id"], "api-lost")
        self.assertEqual([f["stroke_id"] for f in view["frozen_strokes"]], ["red"])

        # PNG 导出（整数舍入发生在导出）
        status, ctype, png = self._call("GET", "/api/export/blocks/0/0.png?matte=white")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "image/png")
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

        # 全局隐藏笔迹
        status, _, body = self._call("POST", "/api/strokes/red/visibility", {"visible": False})
        self.assertEqual(status, 200, body)
        self.assertFalse(json.loads(body)["visible"])

    def test_error_mapping(self):
        status, _, body = self._call("GET", "/api/blocks/9/9")
        self.assertEqual(status, 404)
        status, _, body = self._call("POST", "/api/strokes", {"rects": [[0, 0, 99, 1]], "color": [1, 2, 3], "opacity": 10})
        self.assertEqual(status, 400)
        status, _, _ = self._call("GET", "/api/nope")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
