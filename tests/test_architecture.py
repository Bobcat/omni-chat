"""Check static import boundaries between the app and its layers."""

import ast
from importlib import import_module
from importlib.util import resolve_name
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
LAYERS = ("app.main", "app.api", "app.voice", "app.agent", "app.chats", "app.upstreams")
APP_GROUPS = (*LAYERS, "app.config")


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
    if source in ("app", "app.config") or within(source, "app.agent.prompts"):
        return True
    if within(source, "app.upstreams"):
        return not any(within(target, allowed) for allowed in ("app.upstreams", "app.config"))
    if source == "app.api.access" and within(target, "app.api"):
        return True
    if source == "app.api.models" and target == "app.api.temporary":
        return True
    if source in ("app.chats.turns", "app.chats.files") and target == "app.chats.store":
        return True
    if source in ("app.agent.tool_loop", "app.agent.tool_batch"):
        if within(target, "app.agent.tools"):
            return target != "app.agent.tools.contract"
        if target in ("app.agent.temporary", "app.agent.tool_loop"):
            return True
    if within(source, "app.agent.tools"):
        if within(target, "app.chats"):
            return target != "app.chats.files"
        if target == "app.agent.tools.available":
            return True
    for package in ("app.agent.tools", "app.agent.history"):
        if within(source, package) and within(target, "app.agent"):
            return not (within(target, package) or within(target, "app.agent.prompts"))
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
    @classmethod
    def setUpClass(cls):
        cls.modules = {}
        for path in (ROOT / "app").rglob("*.py"):
            name = ".".join(path.relative_to(ROOT).with_suffix("").parts)
            cls.modules[name.removesuffix(".__init__")] = path

    def test_examples(self):
        cases = [
            ("app.main", "from app.api.models import ModelSwitch", False),
            ("app.api.models", "from app.main import app", True),
            ("app.api.models", "from .temporary import temporary_session", True),
            ("app.api.models", "from .access import public_request", False),
            ("app.api.access", "from . import models", True),
            ("app.voice.session", "from app.agent.tool_loop import Conversation", False),
            ("app.agent.tool_loop", "from app.voice import session", True),
            ("app.agent.tool_loop", "from .tools import web_search", True),
            ("app.agent.tool_loop", "from .tools import available", True),
            ("app.agent.tool_loop", "from .tools.contract import ReplyTool", False),
            ("app.agent.tool_loop", "from . import temporary", True),
            ("app.agent.tool_loop", "from .tool_batch import run_batch", False),
            ("app.agent.tool_batch", "from .tools.contract import PreparedCall", False),
            ("app.agent.tool_batch", "from .tools import bash", True),
            ("app.agent.tool_batch", "from . import tool_loop", True),
            ("app.agent.tool_batch", "from . import temporary", True),
            ("app.agent.temporary", "from .tool_loop import Conversation", False),
            ("app.agent.tools.bash", "from . import available", True),
            ("app.agent.tools.bash", "from app.chats.files import ChatFiles", False),
            ("app.agent.tools.web_search", "from app.chats.store import ChatStore", True),
            ("app.agent.tools.contract", "from ...chats import turns", True),
            ("app.agent.tools.available", "from . import bash", False),
            ("app.agent.history.render", "from ..prompts import history", False),
            ("app.agent.tools.bash", "from app.agent.prompts import tools as prompts", False),
            ("app.agent.history.render", "from ..tools.contract import ReplyTool", True),
            ("app.agent.tools.bash", "from ..history import tokens", True),
            ("app.chats.store", "from ..agent.tool_loop import Conversation", True),
            ("app.chats.store", "from .turns import ChatTurn", False),
            ("app.chats.turns", "from ..agent.prompts.history import INTERRUPTED_MARKER", True),
            ("app.chats.turns", "from .store import ChatStore", True),
            ("app.chats.files", "from .store import ChatStore", True),
            ("app.chats.files", "from app.upstreams.sandbox.files import Entry", False),
            ("app.upstreams.llm.client", "from app.agent.prompts import reply", True),
            ("app.upstreams.asr.pool", "from app.config import SAMPLE_RATE_HZ", False),
            ("app.upstreams.sandbox.client", "from ...agent.tools.contract import ToolError", True),
            ("app.config", "from app.agent import tool_loop", True),
            ("app.agent.prompts", "from app.config import LIMITS", True),
            ("app.agent.prompts.tools", "from app.config import LIMITS", True),
            ("app.newpkg.x", "from app.agent.tools import bash", True),
            ("app.agent.tools.bash", "from app.newpkg import x", True),
            ("app.upstreams.sandbox.client", "from sandbox_pool import ipc", True),
        ]
        for source in ("app.agent.tools.bash", "app.agent.history.render"):
            cases.extend([(source, "from .. import tool_loop", True), (source, "from .. import temporary", True)])
        for source, code, rejected in cases:
            with self.subTest(source=source, code=code):
                (_, target), = imports(code, source.rpartition(".")[0], self.modules)
                self.assertEqual(forbidden(source, target), rejected)

    def test_prompts_only_define_text(self):
        for module in self.modules:
            if module.startswith("app.agent.prompts."):
                for name, value in vars(import_module(module)).items():
                    if not name.startswith("__"):
                        self.assertIsInstance(value, str, f"{module}.{name}")

    def test_repository_imports(self):
        violations = []
        for source, path in sorted(self.modules.items()):
            if within(source, "app") and not known_app_module(source):
                violations.append(f"{path.relative_to(ROOT)}: {source} has no declared dependency rules")
            package = source if path.name == "__init__.py" else source.rpartition(".")[0]
            for line, target in imports(path.read_text(encoding="utf-8"), package, self.modules):
                if forbidden(source, target):
                    violations.append(f"{path.relative_to(ROOT)}:{line}: {source} imports {target}")
        self.assertFalse(violations, "\n".join(violations))
