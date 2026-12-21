"""S1-S4 end to end in the simulator with scripted inputs and a scripted LLM (Phase 2 AC).

The fake LLMs play what Gemini would do, including tool calls; everything else is real:
the simulator loop, both agents and their tools, the orchestrator, the policy engine and
the database.
"""

import aiosqlite
from conftest import SEED_DAY, FakeLLM, call

from app import db
from app.config import Settings
from app.orchestrator.case_manager import CaseManager, Timeouts
from app.orchestrator.events import CaseState
from app.sim import SimRecipientChannel, Transcript, run_scenario, scripted

TIMEOUTS = Timeouts(ring_s=5, recipient_leg_max_s=5, courier_wait_update_s=5, max_courier_wait_s=5)
SLOT = "SLOT-20270105-AM"  # first slot after SEED_DAY


async def play(
    conn: aiosqlite.Connection,
    courier_llm: FakeLLM,
    courier_lines: list[str],
    recipient_llm: FakeLLM | None = None,
    recipient_lines: list[str] | None = None,
    no_answer: bool = False,
) -> tuple[CaseManager, str, Transcript]:
    t = Transcript(echo=False)
    channel = SimRecipientChannel(
        recipient_llm or FakeLLM(), scripted(recipient_lines or []), t, no_answer=no_answer
    )
    manager = CaseManager(conn, Settings(_env_file=None), channel, TIMEOUTS, today=SEED_DAY)
    case_id = await run_scenario(manager, courier_llm, scripted(courier_lines), t)
    assert case_id is not None
    await manager.close()
    return manager, case_id, t


def said(t: Transcript, who: str) -> list[str]:
    return [text for speaker, text in t.lines if speaker == who]


async def test_s1_neighbour_handoff(conn: aiosqlite.Connection) -> None:
    courier = FakeLLM(
        [call("identify_stop", driver_id="seven", stop_number="fourteen")],
        ["Stop 14, Zilverbloemgracht. Calling the recipient now. "],
        ["Leave it with Sam at number 12 and take a photo. "],  # phrases the outcome event
        [call("confirm_courier_done")],
        ["Thanks, bye. "],
    )
    recipient = FakeLLM(
        ["You can choose a neighbour, a safe place, a pickup point or redelivery. "],
        ["Sam at number 12, is that right? "],
        [
            call(
                "select_option",
                option_code="NEIGHBOUR",
                neighbour_house_number="twelve",
                neighbour_name="Sam",
            )
        ],
        ["Done, thank you. ", call("end_call", reason="confirmed")],
        ["Goodbye. "],
    )
    m, case_id, t = await play(
        conn,
        courier,
        ["Driver seven, stop fourteen, nobody home.", "Done, left it with Sam."],
        recipient,
        ["Yes, hi.", "Leave it with my neighbour Sam at number 12.", "Yes."],
    )
    record = m.live(case_id).record
    assert record.state == CaseState.CLOSED
    assert record.outcome is not None and record.outcome.code == "NEIGHBOUR"
    assert record.outcome.params == {"neighbour_house_number": 12, "neighbour_name": "Sam"}
    assert record.decided_by == "recipient"
    assert "They've picked up." in said(t, "courier-agent")
    # the outcome event reached the courier agent with the template instruction
    event_turn = courier.calls[2][-1].parts[0].text  # type: ignore[index]
    assert event_turn.startswith("[EVENT] outcome outcome=NEIGHBOUR decided_by=recipient")
    assert "Leave it with Sam at number 12, and take a photo." in event_turn
    # the recipient agent was greeted with the SPEC opening and saw its case state
    # D-018: the server started the call from identify_stop; the model never called a tool for it
    identify_result = courier.calls[1][-1].parts[0].function_response.response  # type: ignore[union-attr,index]
    assert identify_result["recipient"].startswith("calling now")
    assert said(t, "recipient-agent")[0].startswith("Hi, this is FirstDrop calling about your")
    assert '"shop": "Bloom & Co"' in recipient.systems[0]
    transcript = await db.list_transcript(conn, case_id)
    assert {row["leg"] for row in transcript} == {"courier", "recipient"}


async def test_s2_guardrail_rejects_safe_place_then_redelivery(conn: aiosqlite.Connection) -> None:
    courier = FakeLLM(
        [call("identify_stop", driver_id="7", stop_number=15)],
        ["Stop 15. Calling the recipient. "],
        ["Keep the parcel on the van, redelivery tomorrow morning. "],
        [call("confirm_courier_done")],
        ["Bye. "],
    )
    recipient = FakeLLM(
        ["You can choose a neighbour who signs, a pickup point or redelivery. "],
        # the LLM tries the disallowed option anyway: the server must refuse it
        [call("select_option", option_code="SAFE_PLACE", location="at the door")],
        ["Sorry, this parcel needs a signature, so I can't leave it at the door. "],
        [call("get_redelivery_slots")],
        ["Tomorrow nine to one, is that right? "],
        [call("select_option", option_code="REDELIVERY", slot_id=SLOT)],
        ["Booked, thank you. ", call("end_call", reason="confirmed")],
        ["Goodbye. "],
    )
    m, case_id, t = await play(
        conn,
        courier,
        ["Driver seven, stop fifteen, nobody answers.", "Okay, done."],
        recipient,
        [
            "Hi, yes.",
            "Can you just leave it at the door?",
            "Okay, then redeliver it tomorrow morning.",
            "Yes.",
        ],
    )
    record = m.live(case_id).record
    assert record.state == CaseState.CLOSED
    assert record.outcome is not None and record.outcome.code == "REDELIVERY"
    validations = [d for d in await db.list_decisions(conn, case_id) if d["kind"] == "validate"]
    assert [(v["request"]["code"], v["accepted"]) for v in validations] == [
        ("SAFE_PLACE", False),
        ("REDELIVERY", True),
    ]
    # the refusal reason went back to the recipient model
    refusal = recipient.calls[2][-1].parts[0].function_response.response  # type: ignore[union-attr,index]
    assert refusal == {"accepted": False, "reason": "SAFE_PLACE is not allowed for this parcel"}


async def test_s3_no_answer_gets_pickup_point_default(conn: aiosqlite.Connection) -> None:
    courier = FakeLLM(
        [call("identify_stop", driver_id="7", stop_number=16)],
        ["Stop 16. Calling them. "],
        ["No answer. Keep it, it goes to Kiosk De Zilvermeeuw. "],
        [call("confirm_courier_done")],
        ["Bye. "],
    )
    m, case_id, t = await play(
        conn,
        courier,
        ["Driver seven, stop sixteen, no one home.", "Got it, done."],
        no_answer=True,
    )
    record = m.live(case_id).record
    assert record.state == CaseState.CLOSED
    assert record.outcome is not None and record.outcome.code == "PICKUP_POINT"
    assert record.decided_by == "default"
    event_turn = courier.calls[2][-1].parts[0].text  # type: ignore[index]
    assert "They didn't answer." in event_turn and "Kiosk De Zilvermeeuw" in event_turn


async def test_s4_preauthorised_safe_place_without_calling(conn: aiosqlite.Connection) -> None:
    courier = FakeLLM(
        [call("identify_stop", driver_id="7", stop_number=17)],
        ["Pre-authorised: leave it behind the blue garden gate and take a photo. "],
        [call("confirm_courier_done")],
        ["Bye. "],
    )
    recipient = FakeLLM()  # must never be used
    m, case_id, t = await play(
        conn,
        courier,
        ["Driver seven, stop seventeen, nobody home.", "Done, it's behind the gate."],
        recipient,
    )
    record = m.live(case_id).record
    assert record.state == CaseState.CLOSED
    assert record.decided_by == "policy"
    assert record.outcome is not None and record.outcome.params == {
        "location": "behind the blue garden gate"
    }
    assert recipient.calls == []
    mentions = sum(line.count("blue garden gate") for line in said(t, "courier-agent"))
    assert mentions == 1  # spoken once, not repeated from an outcome event
    identify_result = courier.calls[1][-1].parts[0].function_response.response  # type: ignore[union-attr,index]
    assert (
        identify_result["instruction"] == "Leave it behind the blue garden gate and take a photo."
    )


async def test_courier_hangs_up_while_recipient_rings(conn: aiosqlite.Connection) -> None:
    courier = FakeLLM(
        [call("identify_stop", driver_id="7", stop_number=14)],
        ["Calling them. "],
        ["They hung up. Keep it for redelivery tomorrow. "],  # phrases the outcome event
        ["Okay, bye. "],
    )
    recipient = FakeLLM(["Hello? "])
    m, case_id, _ = await play(
        conn,
        courier,
        ["Driver seven, stop fourteen.", "Never mind, I'm off."],
        recipient,
        [],  # recipient hangs up immediately -> default outcome first
    )
    record = m.live(case_id).record
    assert record.state == CaseState.CLOSED and record.decided_by == "default"
    events = await db.list_case_events(conn, case_id)
    assert [e["data"]["to"] for e in events if e["type"] == "state"][-2:] == [
        "COURIER_GONE",
        "CLOSED",
    ]


async def test_unknown_stop_is_reported_not_crashed(conn: aiosqlite.Connection) -> None:
    courier = FakeLLM(
        [call("identify_stop", driver_id="7", stop_number=99)],
        ["I can't find stop 99. Which stop? "],
    )
    t = Transcript(echo=False)
    manager = CaseManager(conn, Settings(_env_file=None), None, TIMEOUTS, today=SEED_DAY)
    case_id = await run_scenario(manager, courier, scripted(["Driver seven, stop 99."]), t)
    assert case_id is None
    result = courier.calls[1][-1].parts[0].function_response.response  # type: ignore[union-attr,index]
    assert result["found"] is False
