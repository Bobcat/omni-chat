"""Build model messages from earlier turns, including exchanges retained by Auto."""

from typing import Any

from app.agent.history.tokens import prose_tokens
from app.agent.prompts import history as prompts
from app.chats.turns import ChatTurn


def turn_history(turn: ChatTurn, mode: str, position: int | None = None) -> list[dict[str, Any]]:
    if turn.status == "failed":
        return []
    history = [turn.messages[0]]
    if mode in ("full", "placeholder", "auto"):
        outcomes = {o["call_id"]: o["outcome"] for o in turn.tool_outcomes}
        bodies = {m["tool_call_id"]: (j, m["content"]) for j, m in enumerate(turn.messages) if m["role"] == "tool"}
        pending = []
        for message in turn.messages[1:]:
            if message["role"] != "assistant":
                continue
            if message["content"].strip():
                pending.append(message["content"])
            calls = [c for c in message.get("tool_calls", ()) if c["id"] in outcomes and c["id"] in bodies]
            if not calls:
                continue
            history.append({"role": "assistant", "content": "\n\n".join(pending), "tool_calls": calls})
            pending.clear()
            for call in calls:
                key = call["id"]
                j, content = bodies.pop(key)  # A rejected duplicate ID cannot reuse this result.
                if mode == "placeholder" or (mode == "auto" and len(content.encode()) > 500):
                    address = "" if position is None else prompts.RESULT_ADDRESS.format(turn=position, message=j)
                    content = prompts.TOOL_PLACEHOLDER.format(status=outcomes[key], address=address)
                history.append({"role": "tool", "tool_call_id": key, "content": content})
        text = "\n\n".join(pending)
    else:
        text = turn.assistant
    if turn.status == "interrupted":
        text = f"{text.rstrip()}\n\n{prompts.INTERRUPTED_MARKER}".strip()
    elif turn.continued_after_limit and turn.rounds[-1].get("finish_reason") == "length":
        text = f"{text.rstrip()}\n\n{prompts.OUTPUT_LIMIT_MARKER}".strip()
    if mode == "minimal" and turn.tool_outcomes:
        summary = ", ".join(f"{'unknown_tool' if o.get('unknown') else o['name']} ({o['outcome']})"
                            for o in turn.tool_outcomes)
        text = f"[Tools used: {summary}]\n\n{text}"
    history.append({"role": "assistant", "content": text})
    return history


def model_history(
    turns: list[ChatTurn], mode: str, full_from=0, linked=False, placeholder_from=0,
) -> list[dict[str, Any]]:
    return [m for i, t in enumerate(turns) if i >= placeholder_from
            for m in turn_history(t, "full" if mode == "auto" and i >= full_from else mode, i if linked else None)]


def history_notice(linked: bool) -> str:
    return prompts.HISTORY_OMITTED if linked else prompts.HISTORY_UNAVAILABLE


def selected_exchange(turns, i, shorten, linked):
    turn = turns[i]
    question, answer = turn_history(turn, "minimal")
    if shorten:
        # Keep the tool outcomes and interruption marker outside the text we shorten.
        text = turn.assistant.strip()
        first, _, rest = text.partition("\n\n")
        middle, _, last = rest.rpartition("\n\n")
        if middle:
            address = prompts.ANSWER_ADDRESS.format(turn=i) if linked else ""
            marker = prompts.ANSWER_OMITTED.format(address=address)
            shorter = answer["content"].replace(text, f"{first}\n\n{marker}\n\n{last}", 1)
            if prose_tokens(shorter) < prose_tokens(answer["content"]):
                answer["content"] = shorter
    return question, answer


def selected_history(turns, selection, linked):
    if not selection or not selection["positions"]:
        return []
    messages = [m for i in selection["positions"]
                for m in selected_exchange(turns, i, i < selection["shortened_before"], linked)]
    messages[0] = {**messages[0], "content": prompts.HISTORY_START + messages[0]["content"]}
    return messages
