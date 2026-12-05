from contextlib import closing
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app


class StaticAssetsTests(TestCase):
    def test_shell_assets_and_relative_imports_share_one_version(self):
        with closing(TestClient(app)) as client:
            page = client.get("/")
            self.assertEqual(page.headers["Cache-Control"], "no-store")
            paths = re.findall(r'="(/assets/[^"]+)"', page.text)
            versions = {path.split("/")[2] for path in paths}
            self.assertEqual(len(versions), 1)
            self.assertGreater(len(paths), 1)
            for path in paths:
                self.assertEqual(client.get(path).status_code, 200)
            prefix = f"/assets/{versions.pop()}"
            for dependency in ("api-client.js", "workflows/chat/audio-capture.worklet.js"):
                self.assertEqual(client.get(f"{prefix}/src/{dependency}").status_code, 200)

    def test_leaf_asset_edit_changes_the_shell_asset_version(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "index.html").write_text('<script src="/static/app.js"></script>')
            module = root / "imported.js"
            module.write_text("export {};")
            with patch("app.main.STATIC_DIR", root), closing(TestClient(app)) as client:
                first = client.get("/").text
                self.assertEqual(client.get("/").text, first)
                module.write_text("export const changed = true;")
                self.assertNotEqual(client.get("/").text, first)
