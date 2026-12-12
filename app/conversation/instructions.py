from app import prompts


def reply_instructions(*, spoken: bool = False, interrupted: bool = False, additional: str = "") -> str:
    return (
        prompts.DEFAULT_ASSISTANT_INSTRUCTIONS
        + (prompts.DEFAULT_VOICE_INSTRUCTIONS if spoken else "")
        + (prompts.DEFAULT_INTERRUPTION_INSTRUCTIONS if interrupted else "")
        + additional
        + prompts.DEFAULT_CLOCK_INSTRUCTIONS
    )
