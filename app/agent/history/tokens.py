"""Estimate token counts and set the token budget for one tool result."""

import json
import re


def tokens(text: str) -> int:
    units = len(re.findall(r"\d|[^\w \t]{1,2}", text))
    return (len(text.encode()) + 4 * units + 4) // 5


def encoded(value) -> int:
    return tokens(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def message_tokens(messages, estimate=tokens) -> int:
    return sum(estimate(m["content"]) + encoded({**m, "content": ""}) for m in messages)


def result_budget(window: int | None) -> int:
    """Return the tokens one tool result may use in this context window."""
    return min(window // 16, 8192) if window else 4096


def prose_tokens(text: str) -> int:
    # Long prose with few digits and punctuation can cost more than the mixed tool/text estimate.
    return max(tokens(text), (len(text.encode()) + 3) // 4)
