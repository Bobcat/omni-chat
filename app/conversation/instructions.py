from app import prompts


def reply_instructions(*, spoken: bool, interrupted: bool, tools_closed: bool) -> str:
    return (
        prompts.DEFAULT_ASSISTANT_INSTRUCTIONS
        + (prompts.DEFAULT_INTERRUPTION_INSTRUCTIONS if interrupted else "")
        + (prompts.DEFAULT_TOOLS_CLOSED if tools_closed else "")
        + (prompts.DEFAULT_VOICE_INSTRUCTIONS if spoken else "")
    )
