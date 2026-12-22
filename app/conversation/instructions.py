from app import prompts


def reply_instructions(*, interrupted: bool, additional: str) -> str:
    return (
        prompts.DEFAULT_ASSISTANT_INSTRUCTIONS
        + prompts.DEFAULT_VOICE_INSTRUCTIONS
        + (prompts.DEFAULT_INTERRUPTION_INSTRUCTIONS if interrupted else "")
        + additional
        + prompts.DEFAULT_CLOCK_INSTRUCTIONS
    )
