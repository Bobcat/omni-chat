"""Check static import boundaries between the app and its layers."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
LAYERS = ("app.main", "app.api", "app.conversation", "app.tools", "app.files", "app.upstreams")
APP_GROUPS = (*LAYERS, "app.config", "app.prompts")


def within(name, package):
    return name == package or name.startswith(package + ".")


def layer(name):
    return next((index for index, package in enumerate(LAYERS) if within(name, package)), None)


def known_app_module(name):
    return name == "app" or any(within(name, package) for package in APP_GROUPS)


def forbidden(source, target):
    if any(within(target, package) for package in ("app.main", "sandbox_pool")):
        return True
    if not within(target, "app"):
        return False
    if not known_app_module(source) or not known_app_module(target):
        return True
    if source in ("app", "app.config", "app.prompts"):
        return True
    if within(source, "app.upstreams"):
        return not any(within(target, allowed) for allowed in ("app.upstreams", "app.config"))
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
            ("app.upstreams.sandbox.client", "from ...tools.contract import ToolError", True),
            ("app.conversation.store", "from .controller import ChatTurn", True),
            ("app.conversation.controller", "from ..tools import web_search", True),
            ("app.conversation.controller", "from . import tool_selection", True),
            ("app.conversation.controller", "from ..tools.contract import ReplyTool", False),
            ("app.tools.run_python", "from app.conversation import tool_selection", True),
            ("app.files", "from app.conversation.store import ChatStore", True),
            ("app.files", "from app.upstreams.sandbox.files import Entry", False),
            ("app.config", "from app.conversation import controller", True),
            ("app.prompts", "from app.tools import web_search", True),
            ("app.newpkg.x", "from app.tools import run_python", True),
            ("app.tools.run_python", "from app.newpkg import x", True),
            ("app.upstreams.sandbox.client", "from sandbox_pool import ipc", True),
        ]
        modules = {
            "app.prompts", "app.main", "app.conversation.controller", "app.conversation.live_voice",
            "app.conversation.realtime_turn_engine", "app.conversation.store", "app.conversation.tool_selection",
            "app.tools.run_python", "app.tools.web_search", "app.newpkg.x",
        }
        for source, code, rejected in cases:
            with self.subTest(source=source, code=code):
                (_, target), = imports(code, source.rpartition(".")[0], modules)
                self.assertEqual(forbidden(source, target), rejected)

    def test_repository_imports(self):
        modules = {}
        for path in (ROOT / "app").rglob("*.py"):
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
