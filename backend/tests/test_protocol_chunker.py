import json

from app.relay.chunker import TextChunker
from app.relay.protocol import (
    DtmfMessage,
    ErrorMessage,
    InfoMessage,
    InterruptMessage,
    PromptMessage,
    SetupMessage,
    TextMessage,
    parse_incoming,
)


def test_parse_every_incoming_type() -> None:
    setup = parse_incoming(
        json.dumps(
            {
                "type": "setup",
                "sessionId": "VX1",
                "callSid": "CA1",
                "accountSid": "AC1",
                "from": "+100",
                "to": "+200",
                "direction": "inbound",
                "customParameters": {"role": "courier"},
                "callerName": "extra field kept",
            }
        )
    )
    assert isinstance(setup, SetupMessage)
    assert setup.from_ == "+100"
    assert setup.customParameters == {"role": "courier"}

    prompt = parse_incoming('{"type":"prompt","voicePrompt":"hi","lang":"en-US","last":true}')
    assert isinstance(prompt, PromptMessage) and prompt.last
    interrupt = parse_incoming(
        '{"type":"interrupt","utteranceUntilInterrupt":"Hel","durationUntilInterruptMs":300}'
    )
    assert isinstance(interrupt, InterruptMessage) and interrupt.durationUntilInterruptMs == 300
    assert isinstance(parse_incoming('{"type":"dtmf","digit":"*"}'), DtmfMessage)
    assert isinstance(parse_incoming('{"type":"error","description":"x"}'), ErrorMessage)
    assert isinstance(parse_incoming('{"type":"info","name":"configUpdated"}'), InfoMessage)


def test_parse_unknown_or_malformed_returns_none() -> None:
    assert parse_incoming('{"type":"mystery"}') is None
    assert parse_incoming("not json") is None
    assert parse_incoming('{"type":"prompt"}') is None  # missing voicePrompt


def test_text_message_omits_unset_fields() -> None:
    assert json.loads(TextMessage(token="Hi ", last=True).to_json()) == {
        "type": "text",
        "token": "Hi ",
        "last": True,
    }


def test_chunker_only_emits_whole_words() -> None:
    chunker = TextChunker()
    assert chunker.feed("Hel") is None
    assert chunker.feed("lo th") == "Hello "
    assert chunker.feed("ere, how") == "there, "
    assert chunker.feed(" are you?") == "how are "
    assert chunker.flush() == "you?"
    assert chunker.flush() == ""
