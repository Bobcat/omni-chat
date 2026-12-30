"""Track speech and silence to detect turn endings and interruptions."""

class RealtimeTurnEngine:
    """Close one user turn after a configurable interval of observed silence."""

    def __init__(self, silence_ms: int, interrupt_ms: int = 560):
        self.silence_ms = silence_ms
        self.last_speech_ms: int | None = None
        self.interrupt_ms = interrupt_ms
        self.overlap_started_ms: int | None = None

    def observe(self, *, audio_ms: int, speech: bool) -> bool:
        if speech:
            self.last_speech_ms = audio_ms
        elif (
            self.last_speech_ms is not None
            and audio_ms - self.last_speech_ms >= self.silence_ms
        ):
            self.last_speech_ms = None
            return True
        return False

    def observe_overlap(self, *, audio_ms: int, speech: bool, playing: bool) -> str | None:
        if speech and self.overlap_started_ms is None:
            self.overlap_started_ms = audio_ms
            return "pause" if playing else None
        if self.overlap_started_ms is None:
            return None
        if not speech:
            self.overlap_started_ms = None
            return "resume" if playing else None
        if audio_ms - self.overlap_started_ms >= self.interrupt_ms:
            self.overlap_started_ms = None
            return "yield"
        return None
