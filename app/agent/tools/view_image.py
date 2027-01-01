"""View one chat file without publishing the decoder's private output."""

import asyncio
import json
from time import monotonic

from app.agent.prompts import tools as prompts
from app.agent.tools.contract import Completed, PreparedCall, ToolError
from app.config import LIMITS
from app.upstreams.sandbox.client import SandboxError
from app.upstreams.sandbox.files import check_path
from app.upstreams.sandbox.image import MAX_IMAGE_BYTES, decode_image


class ViewImage:
    file_access = False  # Never send /chat.json to the decoder.
    definition = {"type": "function", "function": {
        "name": "view_image", "description": prompts.VIEW_IMAGE_DESCRIPTION,
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"], "additionalProperties": False},
    }}

    def __init__(self, runner, owner, files, *, public):
        self.runner, self.owner, self.files = runner, owner, files
        self.public = public
        self.budget = LIMITS.image_calls_per_reply
        self.image = None

    @property
    def unavailable_reason(self):
        if not self.budget:
            return prompts.IMAGE_BUDGET_REACHED
        return None if self.runner.available else "Image viewing is unavailable."

    def budget_status(self):
        return {"image_calls_remaining": self.budget}

    def prepare(self, arguments, *, tool, users):
        if reason := self.unavailable_reason:
            raise ToolError(reason)
        self.budget -= 1
        try:
            fields = json.loads(arguments, object_pairs_hook=tuple)
            if not isinstance(fields, tuple) or len(fields) != 1 or fields[0][0] != "path":
                raise ValueError
            path = fields[0][1]
            if not isinstance(path, str) or not path.startswith("/"):
                raise ValueError
            check_path(path[1:])
        except (ValueError, RecursionError):
            raise ToolError("Provide one file path under /input/ or /output/.") from None
        ready = asyncio.get_running_loop().create_future()

        def admitted():
            self.files.require_owner()
            ready.set_result(monotonic())

        async def run():
            try:
                async with self.files.lock:
                    data = await self.files.read_file(path[1:], MAX_IMAGE_BYTES + 1)
            except (OSError, ValueError):
                raise ToolError("Cannot read that chat file.") from None
            if len(data) > MAX_IMAGE_BYTES:
                raise ToolError("Choose an image up to 8 MiB.")
            try:
                w, h, png = await decode_image(self.runner, self.owner, data, admitted, public=self.public)
                self.files.require_owner()
            except SandboxError as exc:
                raise ToolError(str(exc)) from exc
            except OSError:
                raise ToolError("Cannot read that chat file.") from None
            except ValueError:
                raise ToolError("Use a valid static JPEG, PNG or WebP up to 16 megapixels.") from None
            self.image = (tool["call_id"], png)
            return {"path": path, "bytes": len(data), "width": w, "height": h, "outcome": "succeeded"}

        return PreparedCall(run, ready=ready)

    def finish(self, result):
        return Completed(result)
