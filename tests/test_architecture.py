"""Check static import boundaries between the app, its layers, and the runner."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
LAYERS = ("app.main", "app.api", "app.conversation", "app.tools", "app.upstreams")
FILE_SERVICES = ("app.attachments", "app.transcription", "app.conversation.transcription")


def within(name, package):
    return name == package or name.startswith(package + ".")


def layer(name):
    return next((index for index, package in enumerate(LAYERS) if within(name, package)), None)


def forbidden(source, target):
    if within(source, "runner"):
        return within(target, "app")
    if within(target, "runner") or within(target, "app.main"):
        return True
    if within(source, "app.upstreams") and within(target, "app"):
        return not any(within(target, allowed) for allowed in ("app.upstreams", "app.config"))
    if any(within(source, package) for package in FILE_SERVICES):
        if any(within(target, dependency) for dependency in (
            "app.api", "app.conversation.controller", "app.conversation.tool_selection", "app.tools",
        )):
            return True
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
            ("app.upstreams.llm_pool", "from app import prompts", True),
            ("app.upstreams.asr_pool", "from app.config import SAMPLE_RATE_HZ", False),
            ("app.upstreams.runner.client", "from ...tools.contract import ToolError", True),
            ("app.attachments.service", "from app import main", True),
            ("app.attachments.service", "from ..conversation import controller", True),
            ("app.attachments.service", "from ..conversation.model import ChatTurn", False),
            ("app.attachments.inspection", "from ..tools.contract import ToolError", True),
            ("app.conversation.store", "from .controller import ChatTurn", True),
            ("app.conversation.transcription", "from app.tools.contract import ToolError", True),
            ("app.transcription.service", "from ..conversation import controller", True),
            ("app.transcription.service", "from ..tools.contract import ToolError", True),
            ("app.conversation.controller", "from ..tools import web_search", True),
            ("app.conversation.controller", "from . import tool_selection", True),
            ("app.conversation.controller", "from ..tools.contract import ReplyTool", False),
            ("app.tools.create_csv", "from app.conversation import tool_selection", True),
            ("app.main", "from runner import launcher", True),
            ("runner.launcher", "import app.main", True),
        ]
        modules = {
            "app.prompts", "app.main", "app.conversation.controller", "app.conversation.tool_selection",
            "app.tools.web_search", "runner.launcher",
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
            package = source if path.name == "__init__.py" else source.rpartition(".")[0]
            for line, target in imports(path.read_text(encoding="utf-8"), package, modules):
                if forbidden(source, target):
                    violations.append(f"{path.relative_to(ROOT)}:{line}: {source} imports {target}")
        self.assertFalse(violations, "\n".join(violations))
