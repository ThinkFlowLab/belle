"""A host channel's messages are ingested through the AgentServer, where the configuration selects them."""

from pathlib import Path

from belle_agent.integrations.jiuwenswarm import second_brain_gateway
from belle_agent.integrations.jiuwenswarm.conversation_channel import agent_server_ingest
from belle_agent.integrations.jiuwenswarm.second_brain_gateway import AgentServerIngest

CONFIG = {"second_brain": {"enabled": True, "ingest": {"channels": ["C0DOCS", "public"]}}}
META = {"slack_channel": "C0DOCS", "poster": "U0POSTER", "comment": "see https://example.com/a"}


def test_only_an_enabled_second_brain_ingests_and_nothing_is_selected_before_an_agent_server_binds() -> None:
    assert agent_server_ingest({"second_brain": {"enabled": False}}, "slack") is None
    ingests = agent_server_ingest(CONFIG, "slack")
    assert not ingests.ingests_from("C0DOCS")
    ingests.set_brain_ingest_hook(lambda params: params)
    assert [ingests.ingests_from(name, public=public) for name, public in
            (("C0DOCS", False), ("C0OTHER", True), ("C0OTHER", False))] == [True, True, False]


async def test_a_file_is_staged_where_the_agent_server_reads_and_removed_and_each_link_is_offered(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(second_brain_gateway, "get_agent_sessions_dir", lambda: tmp_path)
    offered = []

    async def hook(params):
        if params["kind"] == "file":
            path = Path(params["path"])
            offered.append((params["kind"], path.parent, path.read_bytes(), params["mime_type"], params["slack"]))
            return {"status": "ingested", "doc_id": "d1"}
        offered.append((params["kind"], params["url"]))
        raise RuntimeError("the page did not load")

    ingests = AgentServerIngest(CONFIG, channel_id="slack")
    ingests.set_brain_ingest_hook(hook)
    results = await ingests.ingest(META["comment"], [{"name": "../notes.txt", "uri": "data:text/plain;base64,aGk="}], META)

    assert offered[0] == ("file", tmp_path / "slack_brain" / "uploads", b"hi", "text/plain", META)
    assert offered[1] == ("link", "https://example.com/a")
    assert [result["status"] for result in results] == ["ingested", "failed"]
    assert list((tmp_path / "slack_brain" / "uploads").iterdir()) == []
