"""Turn context text shared by Slack hosts."""

from belle_agent.silence import NO_REPLY_INSTRUCTION
from belle_agent.platforms.slack.turn_text import event_turn_text


def test_event_turn_text_keeps_trigger_and_silence_contract():
    text = event_turn_text(
        {"type": "reaction_added"}, anchor_ts="2", anchor_thread_ts="1",
        anchored=True, buffered_events="", prompt="Room policy",
        silence_instruction=NO_REPLY_INSTRUCTION,
    )
    assert text.startswith('[slack_event]\n{"type": "reaction_added"}')
    assert "[ts: 2, thread_ts: 1] [trigger: event]" in text
    assert "thread named above" in text
    assert text.endswith(NO_REPLY_INSTRUCTION)
