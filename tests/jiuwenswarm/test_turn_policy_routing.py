import pytest

from belle_agent.turn_policy import conversation_key


@pytest.mark.parametrize(("direct", "shared"), [(True, False), (False, False), (False, True)])
def test_conversation_key_is_the_slack_session_id_for_slack(direct, shared):
    # The JiuwenSwarm Slack channel named its sessions so. JiuwenSwarm keeps each one's history under its id.
    expected = "slack_T1_C1_U1" if direct else "slack_T1_C1" if shared else "slack_T1_C1_1.2"
    assert conversation_key(
        platform="slack", workspace="T1", conversation="C1", sender="U1", thread="1.2",
        direct=direct, shared_session=shared,
    ) == expected
