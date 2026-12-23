from app import prompts


def reply_instructions(*, spoken: bool, interrupted: bool, tools_closed: bool, file_access: bool) -> str:
    return (
        prompts.DEFAULT_ASSISTANT_INSTRUCTIONS
        + (prompts.CHAT_FILE_INSTRUCTIONS if file_access else "")
        + (prompts.DEFAULT_INTERRUPTION_INSTRUCTIONS if interrupted else "")
        + (prompts.DEFAULT_TOOLS_CLOSED if tools_closed else "")
        + (prompts.DEFAULT_VOICE_INSTRUCTIONS if spoken else "")
    )
