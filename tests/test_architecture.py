"""Check static import boundaries between the app, its layers, and the runner."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
LAYERS = ("app.main", "app.api", "app.conversation", "app.tools", "app.upstreams")
FILE_SERVICES = ("app.attachments", "app.transcription", "app.conversation.transcription")
APP_GROUPS = (*LAYERS, *FILE_SERVICES, "app.config", "app.prompts")
FILE_DEPENDENCIES = (
    "app.config", "app.prompts", "app.conversation.model", "app.conversation.store",
    "app.conversation.instructions", "app.upstreams",
)


def within(name, package):
    return name == package or name.startswith(package + ".")


def layer(name):
    return next((index for index, package in enumerate(LAYERS) if within(name, package)), None)


def known_app_module(name):
    return name == "app" or any(within(name, package) for package in APP_GROUPS)


def forbidden(source, target):
    if within(source, "runner"):
        return within(target, "app")
    if within(target, "runner") or within(target, "app.main"):
        return True
    if not within(target, "app"):
        return False
    if not known_app_module(source) or not known_app_module(target):
        return True
    if source in ("app", "app.config", "app.prompts"):
        return True
    if within(source, "app.upstreams"):
        return not any(within(target, allowed) for allowed in ("app.upstreams", "app.config"))
    for package in FILE_SERVICES:
        if within(source, package):
            return not any(within(target, allowed) for allowed in (package, *FILE_DEPENDENCIES))
    if source == "app.conversation.store" and target == "app.conversation.controller":
        return True
    if source == "app.conversation.controller":
        if within(target, "app.tools"):
            return target != "app.tools.contract"
        if target == "app.conversation.tool_selection":
            return True
    origin, destination = layer(source), layer(target)
    return origin is not None and destination is not None and destination < origin


def imports(code, package, modules):
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                candidate = f"{base}.{alias.name}"
                yield node.lineno, candidate if candidate in modules else base


class ArchitectureTests(unittest.TestCase):
    def test_examples(self):
        cases = [
            ("app.upstreams.llm.client", "from app import prompts", True),
            ("app.upstreams.asr.pool", "from app.config import SAMPLE_RATE_HZ", False),
            ("app.upstreams.runner.client", "from ...tools.contract import ToolError", True),
            ("app.attachments.service", "from app import main", True),
            ("app.attachments.service", "from ..conversation import controller", True),
            ("app.attachments.service", "from ..conversation.model import ChatTurn", False),
            ("app.attachments.service", "from ..conversation import live_voice", True),
            ("app.attachments.service", "from ..conversation import realtime_turn_engine", True),
            ("app.attachments.service", "from ..conversation import store", False),
            ("app.attachments.inspection", "from ..tools.contract import ToolError", True),
            ("app.conversation.store", "from .controller import ChatTurn", True),
            ("app.conversation.transcription", "from app.tools.contract import ToolError", True),
            ("app.conversation.transcription", "from . import live_voice", True),
            ("app.conversation.transcription", "from .instructions import reply_instructions", False),
            ("app.transcription.service", "from ..conversation import controller", True),
            ("app.transcription.service", "from ..tools.contract import ToolError", True),
            ("app.conversation.controller", "from ..tools import web_search", True),
            ("app.conversation.controller", "from . import tool_selection", True),
            ("app.conversation.controller", "from ..tools.contract import ReplyTool", False),
            ("app.tools.create_csv", "from app.conversation import tool_selection", True),
            ("app.config", "from app.conversation import controller", True),
            ("app.prompts", "from app.tools import web_search", True),
            ("app.newpkg.x", "from app.tools import create_csv", True),
            ("app.tools.create_csv", "from app.newpkg import x", True),
            ("app.main", "from runner import launcher", True),
            ("runner.launcher", "import app.main", True),
        ]
        modules = {
            "app.prompts", "app.main", "app.conversation.controller", "app.conversation.live_voice",
            "app.conversation.realtime_turn_engine", "app.conversation.store", "app.conversation.tool_selection",
            "app.tools.create_csv", "app.tools.web_search", "app.newpkg.x", "runner.launcher",
        }
        for source, code, rejected in cases:
            with self.subTest(source=source, code=code):
                (_, target), = imports(code, source.rpartition(".")[0], modules)
                self.assertEqual(forbidden(source, target), rejected)

    def test_repository_imports(self):
        modules = {}
        for top in ("app", "runner"):
            for path in (ROOT / top).rglob("*.py"):
                name = ".".join(path.relative_to(ROOT).with_suffix("").parts)
                modules[name.removesuffix(".__init__")] = path

        violations = []
        for source, path in sorted(modules.items()):
            if within(source, "app") and not known_app_module(source):
                violations.append(f"{path.relative_to(ROOT)}: {source} has no declared dependency rules")
            package = source if path.name == "__init__.py" else source.rpartition(".")[0]
            for line, target in imports(path.read_text(encoding="utf-8"), package, modules):
                if forbidden(source, target):
                    violations.append(f"{path.relative_to(ROOT)}:{line}: {source} imports {target}")
        self.assertFalse(violations, "\n".join(violations))
