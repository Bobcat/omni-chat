"""Filter tool protocol text from streamed answers."""

class _ToolTextFilter:
    """Keep unparsed tool protocol frames out of answer text."""

    _QWEN = ("<tool_call>", "<function=", "</tool_call>")
    _DSML = ("<｜｜DSML｜｜ calls>", "<｜｜DSML｜｜ invoke name=", "</｜｜DSML｜｜ calls>")

    def __init__(self, *, answer_only: bool) -> None:
        self.frames = (self._QWEN, self._DSML) if answer_only else (self._QWEN,)
        self.pending = ""
        self.close_marker = ""
        self.discarded = False

    @staticmethod
    def _partial_marker(text: str, marker: str) -> str:
        for size in range(min(len(text), len(marker) - 1), 0, -1):
            if text.endswith(marker[:size]):
                return text[-size:]
        return ""

    def feed(self, delta: str) -> str:
        text = self.pending + delta
        self.pending = ""
        output = []
        while text:
            if self.close_marker:
                end = text.find(self.close_marker)
                if end < 0:
                    self.pending = self._partial_marker(text, self.close_marker)
                    break
                text = text[end + len(self.close_marker):]
                self.close_marker = ""
                continue

            matches = [(index, frame) for frame in self.frames if (index := text.find(frame[0])) >= 0]
            if not matches:
                self.pending = max((self._partial_marker(text, frame[0]) for frame in self.frames), key=len)
                output.append(text[:-len(self.pending)] if self.pending else text)
                break

            start, (opener, invocation, closer) = min(matches, key=lambda match: match[0])
            output.append(text[:start])
            text = text[start:]
            after_open = text[len(opener):]
            function = after_open.lstrip()
            if function.startswith(invocation):
                self.close_marker = closer
                self.discarded = True
                text = function[len(invocation):]
            elif invocation.startswith(function):
                self.pending = text
                break
            else:
                output.append(opener)
                text = after_open
        return "".join(output)

    def finish(self) -> str:
        if self.close_marker or any(self.pending.startswith(frame[0]) for frame in self.frames):
            self.discarded = True
            return ""
        return self.pending
