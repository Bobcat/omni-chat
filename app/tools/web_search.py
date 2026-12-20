import asyncio
from dataclasses import asdict, dataclass
from datetime import date, timedelta
import json
import re
from urllib.parse import urlsplit

import httpx

from app import prompts
from app.config import LIMITS
from app.tools.contract import Completed, MalformedToolArguments, PreparedCall, ToolError


WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": prompts.DEFAULT_WEB_SEARCH_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": LIMITS.search_query_chars,
                    "description": prompts.DEFAULT_WEB_SEARCH_QUERY_DESCRIPTION,
                },
                "language": {
                    "type": "string",
                    "pattern": r"^[a-z]{2,3}(,[a-z]{2,3})?$",
                    "description": prompts.DEFAULT_WEB_SEARCH_LANGUAGE_DESCRIPTION,
                },
                "recent_days": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": LIMITS.search_days,
                    "description": prompts.DEFAULT_WEB_SEARCH_RECENT_DAYS_DESCRIPTION,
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


class WebSearchError(ToolError):
    pass


class MalformedSearchArguments(WebSearchError, MalformedToolArguments):
    pass


INVALID_SEARCH_REQUEST = "The model returned an invalid web search request."


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


class WebSearch:
    def __init__(self, client: httpx.AsyncClient, *, market: str = ""):
        self.client = client
        self.market = market

    @staticmethod
    def prepare(arguments: str) -> SearchRequest:
        try:
            payload = json.loads(arguments, parse_constant=_reject_json_constant)
        except ValueError as exc:
            raise MalformedSearchArguments(INVALID_SEARCH_REQUEST) from exc
        if not isinstance(payload, dict):
            raise MalformedSearchArguments(INVALID_SEARCH_REQUEST)

        try:
            if payload.keys() - {"query", "language", "recent_days"}:
                raise ValueError("invalid search arguments")
            query, language = payload.get("query"), payload.get("language")
            days = payload.get("recent_days")
            if not isinstance(query, str) or not 1 <= len(query.strip()) <= LIMITS.search_query_chars:
                raise ValueError("invalid query length")
            if not isinstance(language, str) or not re.fullmatch(r"[a-z]{2,3}(,[a-z]{2,3})?", language):
                raise ValueError("invalid language")
            if days is not None and (type(days) is not int or not 1 <= days <= LIMITS.search_days):
                raise ValueError("invalid publication window")
        except ValueError as exc:
            raise WebSearchError(INVALID_SEARCH_REQUEST) from exc

        since = date.today() - timedelta(days=days) if days is not None else None
        search_query = f"{query.strip()} lang:{language}"
        if since is not None:
            search_query += f" after:{since.isoformat()}"
        return SearchRequest(payload, search_query, since)

    async def search(self, request: SearchRequest) -> list[SearchResult]:
        try:
            response = await self.client.post(
                "/v1/tools/search", json={"query": request.query, "count": LIMITS.search_results}
            )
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
            if not all(isinstance(value, str) and value.strip() for value in (title, url, summary)):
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
                title.strip(), url, summary.strip()[:LIMITS.search_summary_chars],
                published_at=published_at if isinstance(published_at, str) else None,
            ))
        return results


class SearchTurn:
    definition = WEB_SEARCH_TOOL

    def __init__(self, search: WebSearch, *, spoken: bool, follow_up: bool, budget: int, timeout: float):
        self.search = search
        self.spoken = spoken
        self.follow_up = follow_up
        self.budget = budget
        self.timeout = timeout
        self.next_source = 1

    @property
    def available(self) -> bool:
        return self.budget > 0

    def instructions(self, offered: bool) -> str:
        if self.spoken:
            citations = prompts.DEFAULT_VOICE_SEARCH_CITATIONS
        elif self.follow_up and self.next_source == 1:
            citations = prompts.DEFAULT_TEXT_FOLLOW_UP_CITATIONS
        else:
            citations = prompts.DEFAULT_TEXT_SEARCH_CITATIONS
        market = prompts.DEFAULT_SHOPPING_MARKET_TEMPLATE.format(market=self.search.market) if self.search.market else ""
        if offered:
            return prompts.DEFAULT_WEB_SEARCH_INSTRUCTIONS + citations + market
        return citations + market + prompts.DEFAULT_SEARCH_FINISHED_INSTRUCTIONS

    def prepare(self, arguments: str) -> PreparedCall:
        allowed = self.available
        self.budget = max(0, self.budget - 1)
        request = self.search.prepare(arguments)
        if not allowed:
            raise WebSearchError("The search budget for this reply was reached.")

        async def run(deadline: float) -> list[SearchResult]:
            now = asyncio.get_running_loop().time()
            if now >= deadline:
                raise WebSearchError("The search timed out.")
            try:
                async with asyncio.timeout_at(min(deadline, now + self.timeout)):
                    return await self.search.search(request)
            except TimeoutError as exc:
                raise WebSearchError("The search timed out.") from exc

        return PreparedCall(run, {"arguments": request.arguments, "query": request.query})

    def finish(self, sources: list[SearchResult]) -> Completed:
        results = [{"number": index, **asdict(source)} for index, source in enumerate(sources, self.next_source)]
        self.next_source += len(sources)
        return Completed({"results": results}, {
            "sources": [{"title": source.title, "url": source.url} for source in sources],
        })
