from app import prompts
from app.tools.contract import ReplyTool


def reply_instructions(*, spoken: bool, interrupted: bool, tools_closed: bool, handlers: dict[str, ReplyTool],
                       chat_notice: str = "") -> str:
    file_access = any(handler.file_access for handler in handlers.values())
    return (
        prompts.DEFAULT_ASSISTANT_INSTRUCTIONS
        + (prompts.WEB_SEARCH_INSTRUCTIONS if "web_search" in handlers else "")
        + (prompts.CHAT_FILE_INSTRUCTIONS if file_access else "")
        + chat_notice
        + (prompts.DEFAULT_INTERRUPTION_INSTRUCTIONS if interrupted else "")
        + (prompts.DEFAULT_TOOLS_CLOSED if tools_closed else "")
        + (prompts.DEFAULT_VOICE_INSTRUCTIONS if spoken else "")
    )
