"""Search the web and number the sources returned to the chat."""

import asyncio
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import count
import re
from urllib.parse import urlsplit

import httpx

from app.agent.prompts import tools as prompts
from app.agent.tools.contract import Completed, MalformedToolArguments, PreparedCall, ToolError, parse_arguments
from app.config import LIMITS


_SURROGATE = re.compile(r"[\ud800-\udfff]")

WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": prompts.WEB_SEARCH_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": LIMITS.search_query_chars,
                    "description": prompts.WEB_SEARCH_QUERY_DESCRIPTION,
                },
                "language": {
                    "type": "string",
                    "pattern": r"^[a-z]{2,3}(,[a-z]{2,3})?$",
                    "description": prompts.WEB_SEARCH_LANGUAGE_DESCRIPTION,
                },
                "recent_days": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": LIMITS.search_days,
                    "description": prompts.WEB_SEARCH_RECENT_DAYS_DESCRIPTION,
                },
            },
            "required": ["query", "language"],
            "additionalProperties": False,
        },
    },
}

@dataclass(frozen=True)
class SearchRequest:
    arguments: dict[str, str | int]
    query: str
    since: date | None


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    summary: str
    published_at: str | None = None
    original: str | None = None  # Empty for an image result without an original URL.


class Sources:
    """Only results registered by search authorize another call by number."""

    def __init__(self, first: int):
        self.numbers = count(first)
        self.searches: dict[int, tuple[str, SearchResult]] = {}


class WebSearchError(ToolError):
    pass


class MalformedSearchArguments(WebSearchError, MalformedToolArguments):
    pass


INVALID_SEARCH_REQUEST = "The model returned an invalid web search request."


class WebSearch:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    @staticmethod
    def prepare(arguments: str, *, images=False) -> SearchRequest:
        try:
            payload = parse_arguments(arguments)
        except (ValueError, RecursionError) as exc:
            raise MalformedSearchArguments(INVALID_SEARCH_REQUEST) from exc

        extra = payload.keys() - {"query", "language", "recent_days"}
        if images and extra:
            if extra != {"type"} or payload["type"] != "image":
                raise WebSearchError('Use type "image" or omit type for text search.')
        elif extra:
            raise WebSearchError("Use only query, language and optionally recent_days.")
        query, language = payload.get("query"), payload.get("language")
        days = payload.get("recent_days")
        if not isinstance(query, str) or not query.strip():
            raise WebSearchError("Provide a non-empty string for query.")
        query = query.strip()
        if len(query) > LIMITS.search_query_chars:
            raise WebSearchError(f"The query has {len(query)} characters. Use at most {LIMITS.search_query_chars}.")
        if not isinstance(language, str) or not re.fullmatch(r"[a-z]{2,3}(,[a-z]{2,3})?", language):
            raise WebSearchError('For language, use one or two lowercase codes of 2 or 3 letters, like "nl" or "nl,en".')
        if days is not None and (type(days) is not int or not 1 <= days <= LIMITS.search_days):
            raise WebSearchError(f"Use an integer from 1 to {LIMITS.search_days} for recent_days or omit it.")

        since = date.today() - timedelta(days=days) if days is not None else None
        search_query = f"{query} lang:{language}"
        if since is not None:
            search_query += f" after:{since.isoformat()}"
        return SearchRequest(payload, search_query, since)

    async def search(self, request: SearchRequest) -> list[SearchResult]:
        params = {"query": request.query, "count": LIMITS.search_results}
        images = request.arguments.get("type") == "image"
        if images:
            params.update(type="text_to_image", need_content=False)
        try:
            response = await self.client.post("/v1/tools/search", json=params)
            response.raise_for_status()
            hits = response.json()["results"]
            if not isinstance(hits, list):
                raise ValueError("invalid search results")
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise WebSearchError("The search service could not return results.") from exc

        results = []
        seen = set()
        for hit in hits[:LIMITS.search_results]:
            if not isinstance(hit, dict):
                continue
            title, url = hit.get("title"), hit.get("url")
            summary = hit.get("summary") or hit.get("snippet")
            original = None
            if images:
                image = hit.get("image")
                if not isinstance(image, dict):
                    image = {}
                summary = image.get("image_alt") or summary or title
                original = image.get("originurl")
                if not isinstance(original, str) or not re.match(r"https?://", original, re.I):
                    original = ""
            if not all(isinstance(value, str) and value.strip() for value in (title, url, summary)):
                continue
            if _SURROGATE.search(url) or (original and _SURROGATE.search(original)):
                continue
            try:
                parsed_url = urlsplit(url)
                if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
                    continue
            except ValueError:
                continue
            published_at = hit.get("date")
            if isinstance(published_at, str):
                try:
                    published_at.encode()
                    published_on = date.fromisoformat(published_at[:10])
                except ValueError:
                    published_at = None
                else:
                    if request.since is not None and published_on < request.since:
                        continue
            if url in seen:
                continue
            seen.add(url)
            results.append(SearchResult(
                _SURROGATE.sub("\ufffd", title.strip()), url,
                _SURROGATE.sub("\ufffd", summary.strip()[:LIMITS.search_summary_chars]),
                published_at=published_at if isinstance(published_at, str) else None, original=original,
            ))
        return results


class SearchTurn:
    definition = WEB_SEARCH_TOOL
    file_access = False

    def __init__(self, search: WebSearch, sources: Sources, *, images: bool):
        self.search = search
        self.budget = LIMITS.search_calls_per_reply
        self.sources, self.images = sources, images
        if images:
            self.definition = deepcopy(WEB_SEARCH_TOOL)
            self.definition["function"]["parameters"]["properties"]["type"] = {
                "type": "string", "enum": ["image"], "description": prompts.IMAGE_SEARCH_TYPE,
            }

    @property
    def unavailable_reason(self) -> str | None:
        return None if self.budget else prompts.SEARCH_BUDGET_REACHED

    def budget_status(self) -> dict[str, int | str]:
        if self.budget:
            return {"search_calls_remaining": self.budget}
        return {"search_calls_remaining": 0, "search_status": prompts.SEARCH_EXHAUSTED}

    def prepare(self, arguments: str, *, tool, users) -> PreparedCall:
        if reason := self.unavailable_reason:
            raise WebSearchError(reason)
        self.budget -= 1
        request = self.search.prepare(arguments, images=self.images)

        async def run():
            try:
                async with asyncio.timeout(LIMITS.search_timeout_s):
                    return tool["call_id"], await self.search.search(request)
            except TimeoutError as exc:
                raise WebSearchError("The search timed out.") from exc

        return PreparedCall(run, {"arguments": request.arguments, "query": request.query})

    def finish(self, result) -> Completed:
        call_id, sources = result
        results = []
        pending = {}
        for source in sources:
            number = next(self.sources.numbers)
            pending[number] = call_id, source
            hit = dict(number=number, title=source.title, url=source.url, summary=source.summary,
                       published_at=source.published_at)
            if source.original is not None:
                hit["original_available"] = bool(source.original)
            results.append(hit)
        self.sources.searches.update(pending)
        return Completed({"results": results})
