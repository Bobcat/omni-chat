"""Authorize one exact user link or current search result before contacting web-fetch."""

from contextlib import nullcontext
import json
import re
from secrets import token_hex
from time import time, time_ns
from urllib.parse import urlsplit

from app.agent import prompts
from app.agent.tools.contract import Completed, PreparedCall, ToolError
from app.agent.tools.web_search import Sources
from app.chats.files import TemporaryFiles
from app.config import LIMITS
from app.upstreams.sandbox.files import Entry, check_path
from app.upstreams.web_fetch.client import FetchClient


def user_turn(url, users):
    # A complete whitespace-delimited token, optionally enclosed in prose or Markdown.
    for number, text in users():
        for word in text.split():
            if len(word) > 1 and word[-1] in ".,;:!?" and word[-2] not in ".,;:!?":
                word = word[:-1]
            if word == url or (word[1:-1] == url and word[0] + word[-1] in
                               ('""', "''", "()", "<>", "“”", "‘’", "[]", "``")):
                return number
    raise ToolError("Use a complete URL from a visible user message.")


class FetchTurn:
    file_access = False  # Only Bash receives a transcript.

    def __init__(self, client: FetchClient, sources: Sources, owner, files, search):
        self.client, self.sources, self.owner, self.files = client, sources, owner, files
        self.budget = LIMITS.fetch_calls_per_reply
        description = prompts.WEB_FETCH_DESCRIPTION
        props = {"url": {"type": "string"}, "save_as": {"type": "string", "pattern": "^/output/.+"}}
        if search:
            description += prompts.WEB_FETCH_SOURCE
            props["source"] = {"type": "integer", "minimum": 1}
        self.definition = {"type": "function", "function": {
            "name": "web_fetch",
            "description": description,
            "parameters": {"type": "object", "properties": props, "additionalProperties": False,
                           "required": ["save_as"] if search else ["url", "save_as"]},
        }}

    @property
    def unavailable_reason(self):
        return None if self.budget else "The fetch budget for this reply was reached."

    def budget_status(self):
        return {"fetch_calls_remaining": self.budget}

    def prepare(self, arguments: str, *, tool, users) -> PreparedCall:
        if reason := self.unavailable_reason:
            raise ToolError(reason)
        self.budget -= 1
        try:
            pairs = json.loads(arguments, object_pairs_hook=tuple)
            args = dict(pairs) if isinstance(pairs, tuple) else {}
            if (not args or len(args) != len(pairs) or args.keys() - {"url", "source", "save_as"}
                    or ("url" in args) == ("source" in args)):
                raise ValueError
        except (ValueError, RecursionError):
            raise ToolError("Provide save_as and exactly one of url or source.") from None
        path = args.get("save_as")
        if not isinstance(path, str) or not path.startswith("/output/"):
            raise ToolError("Set save_as to a new file under /output/.")
        try:
            check_path(path[1:])
        except ValueError:
            raise ToolError("Use a valid new file path under /output/.") from None

        number = args.get("source")
        if "source" in args:
            if type(number) is not int or number not in self.sources.searches:
                raise ToolError("Use a web_search result number from an earlier round of this reply.")
            call_id, hit = self.sources.searches[number]
            origin = tool["fetch"] = {"source": number, "search_call_id": call_id}
            url = hit.original if hit.original is not None else hit.url
            if not url:
                raise ToolError("This result has no original image URL. Choose another image.")
        else:
            url = args["url"]
            if not isinstance(url, str) or not re.match(r"https?://", url, re.I):
                raise ToolError("Provide a complete HTTP or HTTPS URL.")
            origin = tool["fetch"] = {"user_turn": user_turn(url, users)}
        url = url.partition("#")[0]
        try:
            host = urlsplit(url).hostname
            if not host or not url.isascii() or len(url) > 4096 or re.search(r"[\x00- \x7f\\]", url):
                raise ValueError
        except ValueError:
            raise ToolError("Invalid web address.") from None

        async def run():
            staging = self.files.staging if isinstance(self.files, TemporaryFiles) else nullcontext()
            async with staging:
                origin["fetch_id"] = token_hex(16)
                try:
                    header, body = await self.client.get(self.owner, url, origin["fetch_id"])
                except BlockingIOError:
                    raise ToolError("Web fetch is busy. Try again later.") from None
                except (OSError, ValueError):
                    raise ToolError("Web fetch is unavailable or returned an invalid reply.") from None
                origin["hops"] = header["hops"]
                if header["status"] != "ok":
                    raise ToolError(f"Web fetch failed ({header['status']}).")
                await self._save(prepared, path[1:], body)
                payload = {"path": path, "bytes": len(body), "media_type": header["media_type"]}
                if any(h["scheme"] == "http" for h in header["hops"]):
                    payload["unencrypted"] = True
                return number, payload, host, url

        prepared = PreparedCall(run)
        return prepared

    async def _save(self, prepared, path, body):
        async with self.files.lock:
            try:
                snapshot = await self.files.load()
                output = [e for e in snapshot if e.path.startswith("output/")]
                if any(e.path == path for e in output):
                    raise ToolError("That file already exists. Choose another path.")
                output.append(Entry(path, body, time_ns()))
                prepared.publication = "unknown"
                await self.files.save(snapshot, tuple(output))
            except ValueError:
                prepared.publication = "discarded"
                raise ToolError("Check the output directory and available file quota.") from None
            except OSError:
                raise ToolError("Could not confirm the download.", files=prepared.publication) from None
            prepared.publication = "changed"
            prepared.file_changes = {"at": time(), "paths": {path: "updated"}}

    def finish(self, result) -> Completed:
        number, payload, title, url = result
        if number is None:
            number = next(self.sources.numbers)
            payload["results"] = [{"number": number, "title": title, "url": url}]
        payload["source"] = number
        return Completed(payload)
