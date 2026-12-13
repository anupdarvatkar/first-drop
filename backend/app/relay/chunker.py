"""Buffer streamed LLM text so TTS only receives whole words (SPEC 8.1)."""


class TextChunker:
    """Emit everything up to the last whitespace; hold back a possibly partial word."""

    def __init__(self) -> None:
        self._buffer = ""

    def feed(self, text: str) -> str | None:
        self._buffer += text
        cut = max(self._buffer.rfind(" "), self._buffer.rfind("\n"))
        if cut < 0:
            return None
        ready, self._buffer = self._buffer[: cut + 1], self._buffer[cut + 1 :]
        return ready if ready.strip() else None

    def flush(self) -> str:
        rest, self._buffer = self._buffer, ""
        return rest
