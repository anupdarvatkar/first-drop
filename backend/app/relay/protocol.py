"""Pydantic models for Conversation Relay WebSocket messages (SPEC 5.3).

Field names follow Twilio's JSON (camelCase). Unknown extra fields are kept, not rejected.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError


class _In(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)


class SetupMessage(_In):
    type: Literal["setup"]
    sessionId: str
    callSid: str
    accountSid: str = ""
    from_: str = Field(default="", alias="from")
    to: str = ""
    direction: str = ""
    customParameters: dict[str, str] = Field(default_factory=dict)


class PromptMessage(_In):
    type: Literal["prompt"]
    voicePrompt: str
    lang: str = ""
    last: bool = True


class InterruptMessage(_In):
    type: Literal["interrupt"]
    utteranceUntilInterrupt: str = ""
    durationUntilInterruptMs: int = 0


class DtmfMessage(_In):
    type: Literal["dtmf"]
    digit: str


class ErrorMessage(_In):
    type: Literal["error"]
    description: str = ""


class InfoMessage(_In):
    type: Literal["info"]


IncomingMessage = Annotated[
    SetupMessage | PromptMessage | InterruptMessage | DtmfMessage | ErrorMessage | InfoMessage,
    Field(discriminator="type"),
]
_incoming = TypeAdapter(IncomingMessage)


def parse_incoming(raw: str) -> IncomingMessage | None:
    """Parse one message from Twilio; None if malformed or of an unknown type."""
    try:
        return _incoming.validate_json(raw)
    except ValidationError:
        return None


class _Out(BaseModel):
    def to_json(self) -> str:
        return self.model_dump_json(exclude_none=True)


class TextMessage(_Out):
    type: Literal["text"] = "text"
    token: str
    last: bool = False
    interruptible: bool | None = None


class EndMessage(_Out):
    type: Literal["end"] = "end"
    handoffData: str = "{}"


class PlayMessage(_Out):
    type: Literal["play"] = "play"
    source: str
    interruptible: bool | None = None
