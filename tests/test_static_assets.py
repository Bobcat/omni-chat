from contextlib import closing
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app


class StaticAssetsTests(TestCase):
    def test_public_notice_explains_chat_history_voice_cleanup_and_search(self):
        origin = "https://chat.example.test"
        with patch.dict(app.state._state, {"public_origin": origin}), closing(TestClient(app, base_url=origin)) as client:
            page = client.get("/")
        _, _, notice = page.text.partition('<dialog id="privacy-notice"')
        self.assertEqual(re.findall(r"<h3>(.*?)</h3>", notice),
                         ["Regular chats", "Temporary Chat", "Voice chat", "Web search"])
        self.assertIn("<p>OmniChat deletes the audio after processing.</p>", notice)
        self.assertIn("OmniChat can include language and date filters", notice)
        self.assertIn("external search provider", notice)
        self.assertNotIn("DeepSeek", notice)

    def test_chat_shell_enforces_same_origin_resources(self):
        with closing(TestClient(app)) as client:
            page = client.get("/")
        policy = dict(directive.split(maxsplit=1) for directive in page.headers["Content-Security-Policy"].split("; "))
        self.assertEqual(policy["default-src"], "'none'")
        for directive in ("script-src", "style-src", "img-src", "font-src", "connect-src"):
            self.assertEqual(policy[directive], "'self'")
        for directive in ("base-uri", "form-action", "frame-ancestors"):
            self.assertEqual(policy[directive], "'none'")
        self.assertEqual(policy["style-src-attr"], "'unsafe-inline'")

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
