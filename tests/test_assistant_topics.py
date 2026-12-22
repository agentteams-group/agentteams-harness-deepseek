from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import matrix_bridge as bridge
from assistant_topics import TopicLifecycle, room_digest, topic_owner


def test_topic_identity():
    client = Mock()
    agent = "@lead:s"
    create = {"sender":agent, "type":"m.room.create", "state_key":""}
    meta = {"sender":agent, "type":"room.meta", "state_key":"", "content":{
        "roomKind":"assistant_topic", "conversationId":"1", "ownerId":"@owner:s", "assistantId":agent}}
    client.request.return_value = [create, meta]
    assert topic_owner(client, "!room:s", agent) == "@owner:s"
    for bad in ([create, dict(meta, sender="@other:s")], [meta],
                [create, dict(meta, content=dict(meta["content"], assistantId="@other:s"))]):
        client.request.return_value = bad
        assert topic_owner(client, "!room:s", agent) is False
    client.request.return_value = [create]
    assert topic_owner(client, "!room:s", agent) is None


@pytest.mark.parametrize("manager", [True, False])
def test_topic_purge(tmp_path, monkeypatch, manager):
    monkeypatch.setenv("DSH_HOME", str(tmp_path))
    monkeypatch.setenv("AGENTTEAMS_STORAGE_PREFIX", "storage/test")
    monkeypatch.setattr(bridge, "TOPICS", TopicLifecycle())
    calls = Mock()
    monkeypatch.setattr(bridge, "mc", calls)
    room = "!topic:s"
    digest = room_digest(room)
    state = None
    if manager:
        state = bridge.BridgeState.load(tmp_path / "state")
        session, _ = state.session_for(room)
        state.mark_session_ready(room)
        state.begin_event("$old", room)
        state.begin_event("$keep", "!other:s")
        state.save()
        state = bridge.BridgeState.load(state.path)
        assert state.session_for(room) == (session, True)
    else:
        session = "session-message-" + digest[:32] + "-" + "a"*32
    work = tmp_path / ".rooms" / digest
    work.mkdir(parents=True)
    log = tmp_path / "sessions" / "project" / session
    log.mkdir(parents=True)
    keep = log.parent / "session-agentteams-abc"
    keep.mkdir()
    bridge.context_path(room).write_text("{}")
    control = bridge.context_control(state, tmp_path, "worker")
    bridge.TOPICS.enter(room)
    assert control.request(room, "purge") == {"purged":False}
    bridge.TOPICS.leave(room)
    with control.turn(room):
        assert control.request(room, "purge") == {"purged":False}
    assert not calls.called and log.exists()
    calls.side_effect = RuntimeError("storage offline")
    with pytest.raises(RuntimeError):
        control.request(room, "purge")
    assert log.exists()
    calls.side_effect = None
    for _ in range(2):
        assert control.request(room, "purge") == {"purged":True}
    assert not bridge.TOPICS.enter(room)
    calls.assert_any_call("rm", "--recursive", "--force", "storage/test/agents/worker/.dsh/sessions/project/" + session + "/")
    assert not work.exists() and not log.exists() and not bridge.context_path(room).exists()
    assert keep.exists()
    if manager:
        restored = bridge.BridgeState.load(state.path)
        assert room not in restored.data["rooms"]
        assert list(restored.data["events"]) == ["$keep"]
