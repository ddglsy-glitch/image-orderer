"""Exercise transient Python color keys at the 3.4 loopback boundary."""
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image


SCRIPTS = Path(os.environ.get("IMAGE_ORDERER_TEST_SCRIPTS") or
               Path(__file__).resolve().parents[1] / "app/scripts")
sys.path.insert(0, str(SCRIPTS.resolve()))

import catalog_data
from image_zip import color_key, load_json
from local_app_v34 import LocalServer
from rename_files import durable_json


class ColorKeysApiTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="image-orderer-color-keys-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.enterContext(patch.dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(root / 'coordination')))
        self.folder = root / "ME1 synthetic"
        self.folder.mkdir()
        Image.new("RGB", (2, 3), "red").save(self.folder / "STRASSE-1.png")
        report = root / "report.tsv"
        report.write_text("seller-sku\tasin1\nME1-Straße-S\tB012345678\n", encoding="utf-8")
        workspace = root / "workspace"
        catalog_data.update_catalog(report, workspace)
        self.server = LocalServer(workspace)
        self.state = self.server.sessions.open_root(self.folder)
        self.state["files"][0]["color"] = "STRASSE"
        self.state["active_color"] = "STRASSE"
        self.file = self.server.sessions.file(self.state["session_id"])
        durable_json(self.file, self.state)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path, body=None, *, authenticated=True, origin=None, method=None):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            headers["X-Glassbox-Token"] = self.server.token
        if origin is not None:
            headers["Origin"] = origin
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method or ("GET" if body is None else "POST"), path,
                               body=json.dumps(body) if body is not None else None, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_catalog_and_draft_share_keys_without_writing_them_to_disk(self):
        status, catalog = self.request("/api/catalog")
        self.assertEqual(status, 200)
        self.assertIn(["Straße", "strasse", "strasse"], catalog["color_keys"])
        status, state = self.request("/api/session/" + self.state["session_id"])
        self.assertEqual(status, 200)
        self.assertEqual(state["files"][0]["color"], "STRASSE")
        self.assertIn(["STRASSE", "strasse", "strasse"], state["color_keys"])
        status, saved = self.request("/api/save", {
            "session_id": state["session_id"], "revision": state["revision"],
            "layout": [{**state["files"][0], "color": "Straße", "position": 3}],
            "active_color": "Straße",
        })
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["files"][0]["position"], 3)
        self.assertNotIn("color_keys", load_json(self.file))
        self.assertNotIn("color_keys", self.server.sessions.export(saved))

    def test_importing_folder_returns_keys_on_the_nested_session(self):
        status, preview = self.request("/api/drop/preview", {"paths": [str(self.folder)]})
        self.assertEqual(status, 200, preview)
        status, result = self.request("/api/drop/apply", {"preview_id": preview["preview_id"], "choice": "resume"})
        self.assertEqual(status, 200, result)
        self.assertIn(["STRASSE", "strasse", "strasse"], result["session"]["color_keys"])

    def test_unknown_manual_labels_use_exact_python_semantics(self):
        labels = ("Σ", "ς", "İ", "Ｌｉｍｅ\u0085Green", "Grey-Purple", "__proto__")
        for label in labels:
            with self.subTest(label=label):
                status, result = self.request("/api/color-key", {"label": label})
                self.assertEqual(status, 200)
                self.assertEqual(result, {"color_keys": [[label, catalog_data.color_spelling(label), color_key(label)]]})

    def test_manual_label_endpoint_rejects_untrusted_origins_and_invalid_input(self):
        # The server rejects these headers before reading a body. Avoid leaving
        # unread bytes when Windows closes the connection and check the exact rejection.
        status, denied = self.request("/api/color-key", method="POST", authenticated=False)
        self.assertEqual(status, 400)
        self.assertIn("本机会话已失效", denied["error"])
        status, denied = self.request("/api/color-key", method="POST", origin="http://example.invalid")
        self.assertEqual(status, 400)
        self.assertIn("不接受其他网页", denied["error"])
        status, invalid = self.request("/api/color-key", {"label": ["Purple"]})
        self.assertEqual(status, 400)
        self.assertIn("请输入颜色名", invalid["error"])


if __name__ == "__main__":
    unittest.main()
