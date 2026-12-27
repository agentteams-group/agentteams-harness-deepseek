import os
import json
from importlib.util import find_spec
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(os.environ.get("AT_SOURCE", Path(__file__).resolve().parents[2])) / "shared/lib"))
import matrix_bridge as bridge
from task_recovery import RecoveryConflict, RecoveryUnavailable


class ManagedMatrixTest(unittest.TestCase):
    def test_discovered_dm_controls_survive_next_poll_and_recheck_membership(self):
        client = Mock()
        active = dict(room_id="!dm", sender="@admin", event_id="$run")
        rooms = {"!dm": "personal"}
        event = dict(active, event_id="$extra", intent="control", native_committed=False,
                     execution_control=dict(agent_id="@bot", run_id="$run", action="steer"))
        batch = bridge.DirectBatch([event], rooms, set())
        rooms.clear()  # Next sync has only configured rooms until pending inputs resolve.
        accepted = set()
        steer = Mock(side_effect=[None, True])
        client.request.return_value = {"joined": {"@bot": {}, "@admin": {}, "@other": {}}}
        self.assertFalse(batch.poll(client, active, "@bot", steer, accepted))
        steer.assert_not_called()
        client.request.return_value["joined"].pop("@other")
        for _ in range(3):
            self.assertFalse(batch.poll(client, active, "@bot", steer, accepted))
        self.assertEqual(steer.call_count, 2)
        self.assertEqual(accepted, {"$extra"})
        stop = dict(event, event_id="$stop", execution_control=dict(event["execution_control"], action="stop"))
        batch = bridge.DirectBatch([stop], {"!dm": "personal"}, set())
        with patch.object(bridge, "execution_status") as status:
            for invalid in (dict(active, event_id="$old"), dict(active, sender="@other"), dict(active, room_id="!other")):
                self.assertFalse(batch.poll(client, invalid, "@bot", steer, accepted))
            status.assert_not_called()
            self.assertTrue(batch.poll(client, active, "@bot", steer, accepted))
            status.assert_called_once_with(client, active, "stopping")

    def test_saved_inspection_is_quiet_or_delivered_without_wake_reference(self):
        source = {"room_id":"!room:test", "event_id":"$wake", "coordination_session":"coordination-persist:1",
                  "_task_protocol_meta":{"teamharness_coordination":{"kind":"task_persist"}}}
        claim = {"identity":{}, "saved_result":"NO_REPLY", "input":{"input":{"content":{}}},
                 "execution":{"checkpoint":{}}}
        matrix = Mock()
        with patch("worker_matrix_raw.publish_raw_saved", return_value="$sent") as send, patch.object(bridge,"progress_run_id",return_value="r"):
            bridge.deliver_managed_message(Mock(), matrix, claim, source, "@leader:test", set())
            send.assert_not_called()
            matrix.message_complete.assert_called_once()
            claim["saved_result"] = "Review required"
            bridge.deliver_managed_message(Mock(), matrix, claim, source, "@leader:test", set())
            self.assertNotIn("m.relates_to", send.call_args.kwargs["content"])
            self.assertNotIn("org.agentteams.progress_only", send.call_args.kwargs["content"])

    def test_media_steer_uses_native_workspace_before_acceptance(self):
        with tempfile.TemporaryDirectory() as root:
            client = Mock()
            client.download_media.return_value = (b"picture", "image/png")
            native = Mock(return_value=True)
            group = Mock()
            control = {"action": "steer", "key": "source", "event_id": "$photo", "kind": "image",
                       "sender": "@human:test", "mxc_url": "mxc://test/photo", "body": "inspect it",
                       "filename": "sample.png"}
            steer = bridge.media_steer(native, client, "!room:test", Path(root))
            bridge.poll_group_steers(group, [control], steer)
            event = native.call_args.args[0]
            self.assertEqual(event["source_key"], "source")
            self.assertIn("inspect it", event["body"])
            self.assertIn("sample.png", event["body"])
            self.assertEqual(next(Path(root).rglob("*.png")).read_bytes(), b"picture")
            group.settle.assert_called_once_with(control, "accepted", "")
            client.download_media.side_effect = OSError("missing")
            self.assertFalse(steer({**control, "kind": "file", "event_id": "$file"}))
            native.assert_called_once()

    def test_group_steer_retries_durability_and_only_requeues_unapplied_inputs(self):
        supplement = {"action": "steer", "key": "original"}
        for responses, outcomes in [
            ([RecoveryUnavailable("write failed"), True], [("accepted", "")]),
            ([RecoveryUnavailable("write failed"), None], [("rejected", "run_ended")]),
            ([None, None], [("rejected", "run_ending")]),
        ]:
            with self.subTest(outcomes=outcomes):
                controls = bridge.TaskRoomControls(None, "!task:test", "@human:test", {})
                controls.group = Mock()
                controls.group.poll.side_effect = [[dict(supplement)], []]
                steer = Mock(side_effect=responses)
                for response in responses:
                    if isinstance(response, RecoveryUnavailable):
                        with self.assertRaises(RecoveryUnavailable):
                            controls.poll(steer)
                    else:
                        self.assertFalse(controls.poll(steer))
                controls.close("completed")
                self.assertEqual(steer.call_count, 2)
                self.assertEqual([call.args[1:] for call in controls.group.settle.call_args_list], outcomes)

    def test_flush_only_confirmed_handoffs_and_retry_after_storage_failure(self):
        folder = self.workspace / 'sessions/.task-handoffs'
        folder.mkdir(parents=True)
        session = 'session-task-' + 'a' * 32
        path = folder / (session + '.json')
        assignment = {'eventId': '1' * 32, 'taskId': 'next', 'status': 'queued'}
        notice = {'eventId': '2' * 32, 'status': 'queued'}
        result = {'task': {'id': 'node'}, 'assignments': [assignment], 'notification': notice}
        path.write_text(json.dumps({'sessionId': session, 'result': result}))
        confirmed = [{'receiptId': json.dumps(['dispatch', assignment['eventId'], 'matrix:$sent']), 'fact': 'sent'}]
        with patch.dict(os.environ, {'DSH_HOME': str(self.workspace)}), \
                patch.object(bridge, 'confirmed_task_handoffs', side_effect=[[], confirmed, confirmed]) as check, \
                patch.object(bridge.subprocess, 'run') as runner, \
                patch.object(bridge, 'sync_sessions', side_effect=[OSError('offline'), None]):
            bridge.flush_task_handoffs('worker', '@worker:test')
            runner.assert_not_called()
            bridge.flush_task_handoffs('worker', '@worker:test')
            self.assertEqual(json.loads(path.read_text())['result'], result)
            bridge.flush_task_handoffs('worker', '@worker:test')
            self.assertEqual(check.call_args.args[1], '@worker:test')
            submitted = json.loads(runner.call_args.kwargs['env']['TEAMHARNESS_DSH_CONFIRMED_HANDOFF'])
            self.assertEqual(submitted['pending']['result'], result)
            self.assertEqual(json.loads(path.read_text())['result'], {**result, 'assignments': []})
            self.assertEqual(runner.call_count, 2)
            self.assertEqual(runner.call_args.kwargs['env']['TEAMHARNESS_DSH_SESSION_ID'], session)

    def setUp(self):
        self.event = {"event_id": "$source", "room_id": "!dm", "input": {
            "sender": "@owner", "type": "m.room.message", "content": {"msgtype": "m.text", "body": "build"}}}
        self.native = {**self.event, "sender": "@owner", "kind": "text", "source_key": "key"}
        self.temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.workspace = Path(self.temporary)
        self.matrix = Mock()
        self.identity = {"event_key": "key", "instance_id": "new", "process_id": "p", "generation": 3}
        self.claim = {"identity": self.identity, "input": self.event, "recovery": "resume",
                      "execution": {"checkpoint": {}}, "checkpoint_digest": "cp3", "resume_text": "continue two"}
        self.matrix.message_claim.return_value = self.claim
        self.sessions, self.client = Mock(), Mock()
        self.client.request.return_value = {"event": {"room_id": "!dm", "event_id": "$source"}, "events_before": []}
        self.sessions.load.return_value = {"generation": 3, "checkpoint_digest": "cp3"}

    def test_projected_sender_policy_before_discovery_and_control_classification(self):
        def classify(transport):
            return bridge.managed_matrix_event(self.event, {"!dm": "personal"}, "@agent", set(), transport)
        self.assertIsNone(classify({"dm": {"policy": "allowlist", "allowFrom": ["@other"]}}))
        self.assertIsNone(classify({"dm": {"policy": "disabled"}}))
        self.assertEqual(classify({"dm": {"policy": "allowlist", "allowFrom": ["@owner"]}})[0], "message")
        self.event["input"]["content"]["com.agentteams.control"] = {"action": "stop"}
        self.assertEqual(classify({})[0], "control")
        self.event["input"]["unsigned"] = {"redacted_because": {"event_id":"$redaction"}}
        self.assertIsNone(classify({}))

    def test_control_in_a_new_joined_task_room_does_not_require_static_room_mapping(self):
        self.event["input"]["content"]["org.agentteams.coordination"] = {}
        packet = {"text": "Review the submitted task", "session_id": "coordination-submission:id",
                  "meta": {"teamharness_coordination": {"kind": "task_submitted", "id": "a" * 32, "task_id": "T"}}}
        with patch("task_coordination.notification", return_value=packet):
            self.assertEqual(bridge.managed_matrix_event(self.event, {}, "@agent", set(), {})[:2], ("message", None))
        self.event["input"]["content"].pop("org.agentteams.coordination")
        self.assertIsNone(bridge.managed_matrix_event(self.event, {}, "@agent", set(), {}))

    def test_authorized_task_room_invite_is_joined_before_assignment(self):
        self.client.request.return_value = {"joined_rooms": ["!task"]}
        event = {"type": "m.room.member", "state_key": "@agent", "sender": "@leader",
                 "content": {"membership": "invite"}}
        transport = {"groupPolicy": "allowlist", "groupAllowFrom": ["@leader"]}
        bridge.managed_rooms(self.client, {"rooms": {"invite": {"!task": {"invite_state": {"events": [event]}}}}}, {}, "@agent", transport)
        self.client.request.assert_any_call("POST", "/_matrix/client/v3/join/%21task", {})

    def recover(self, poll_control=None):
        return bridge.recover_message(self.client, self.matrix, self.sessions, self.native, "@agent", set(), "worker", self.workspace, 10, admit=lambda *_: True, poll_control=poll_control)

    def test_saved_result_and_unknown_side_effect_do_not_start_dsh(self):
        native = self.enterContext(patch.object(bridge, "run_dsh"))
        deliver = self.enterContext(patch.object(bridge, "deliver_managed_message"))
        for mode in ("verify", "done", "backfill", "deliver"):
            self.claim["recovery"] = mode
            self.recover()
        native.assert_not_called()
        deliver.assert_called_once()
        self.sessions.load.assert_not_called()

    def test_fenced_message_does_not_hold_the_room_after_restart(self):
        old = {**self.native, "intent": "message", "source_key": "old"}
        new = {**self.native, "intent": "message", "source_key": "new"}
        later = {**self.native, "intent": "message", "source_key": "later"}
        self.matrix.message.side_effect = [{"recovery": "verify"}, {"recovery": "resume"}]
        running = {}

        def start(source):
            running[source["room_id"]] = source

        bridge.start_managed_messages((old, new, later), running, self.matrix, start, threading.Event())
        self.assertEqual(running, {"!dm": new})
        self.assertEqual([call.args[0] for call in self.matrix.message.call_args_list], ["old", "new"])

    def test_unavailable_execution_lookup_does_not_hold_other_room(self):
        old = {**self.native, "intent": "message", "source_key": "old"}
        new = {**self.native, "intent": "message", "source_key": "new", "room_id": "!healthy:test"}
        for status in (404, 409, 412, 503):
            with self.subTest(status=status):
                failed_read = RecoveryUnavailable("fixture execution read failed")
                failed_read.__cause__ = HTTPError("http://fixture", status, "fixture", {}, None)
                self.matrix.message.side_effect = [failed_read, {"recovery": "resume"}]
                start = Mock()
                with patch.object(bridge, "trace_event") as trace:
                    bridge.start_managed_messages((old, new), {}, self.matrix, start, threading.Event())
                start.assert_called_once_with(new)
                trace.assert_called_once_with("matrix.pending_input_deferred",
                    source_key="old", reason="retained_execution_unavailable")

    def test_authorization_failure_from_execution_lookup_is_not_ignored(self):
        old = {**self.native, "intent": "message", "source_key": "old"}
        new = {**self.native, "intent": "message", "source_key": "new", "room_id": "!healthy:test"}
        for status in (401, 403):
            with self.subTest(status=status):
                failure = RecoveryConflict("fixture authorization failed")
                failure.__cause__ = HTTPError("http://fixture", status, "fixture", {}, None)
                self.matrix.message.side_effect = [failure]
                start = Mock()
                with self.assertRaises(RecoveryConflict):
                    bridge.start_managed_messages((old, new), {}, self.matrix, start, threading.Event())
                start.assert_not_called()

    def test_missing_message_session_uses_shared_prompt_and_saves_before_matrix_send(self):
        native = self.enterContext(patch.object(bridge, "run_dsh", return_value="answer"))
        self.enterContext(patch.object(bridge, "sync_sessions"))
        self.enterContext(patch.object(bridge, "native_session_digest", return_value=None))
        timeline = []
        def save(identity, text):
            timeline.append(("save", identity, text))
            return {"execution": {"checkpoint": {"version": 4}}}
        self.matrix.message_save_reply.side_effect = save
        deliver = self.enterContext(patch.object(bridge, "deliver_managed_message", side_effect=lambda *args: timeline.append(("send",))))
        self.recover()
        self.assertEqual(native.call_args.args[0], "continue two")
        self.assertFalse(native.call_args.kwargs["resume"])
        self.assertEqual(native.call_args.kwargs["source_key"], "key")
        self.assertEqual(native.call_args.kwargs["identity"], self.identity)
        self.assertEqual(timeline, [("save", self.identity, "answer"), ("send",)])
        self.sessions.remember.assert_not_called()

    def test_successful_reply_does_not_look_up_terminal_native_session(self):
        self.enterContext(patch.object(bridge, "run_dsh", return_value="answer"))
        self.enterContext(patch.object(bridge, "sync_sessions"))
        self.enterContext(patch.object(bridge, "native_session_digest", return_value="a" * 64))
        active = self.sessions.load.return_value
        self.sessions.load.side_effect = [active, RecoveryConflict("work requires delivery or verification, or is terminal")]
        delivered = {"execution": {"checkpoint": {"version": 4, "delivery": "delivered", "reply_event": "$reply"}}}
        sender = self.enterContext(patch.object(bridge, "deliver_managed_message", return_value=delivered))
        self.recover()
        sender.assert_called_once()
        self.sessions.load.assert_called_once()
        self.sessions.remember.assert_not_called()

    @unittest.skipUnless(find_spec("group_matrix"), "shared group control protocol unavailable")
    def test_group_steer_and_stop_use_the_same_dsh_process(self):
        group = Mock()
        steer = {"action": "steer", "key": "supplement", "event_id": "$steer", "body": "updated input"}
        stop = {"action": "stop", "event_id": "$stop"}
        group.poll.return_value = [steer, stop]
        self.matrix._message_owned.return_value = {"execution": {"state": "running"}}
        apply = Mock(return_value=True)

        def run(*args, poll_control, **kwargs):
            self.assertTrue(poll_control(apply))
            raise InterruptedError()

        with patch("group_matrix.GroupRun.start", return_value=group), patch.object(bridge, "sync_sessions"), \
                patch.object(bridge, "run_dsh", side_effect=run) as native:
            self.recover()
        native.assert_called_once()
        apply.assert_called_once_with({**steer, "source_key": "supplement"})
        self.matrix.message_cancel.assert_called_once_with(self.identity)
        self.assertEqual([call.args[:2] for call in group.settle.call_args_list], [(steer, "accepted"), (stop, "stopped")])
        group.close.assert_called_once_with("stopped")

    def test_managed_direct_stop_waits_for_its_native_turn(self):
        self.matrix._message_owned.return_value = {"execution": {"state": "running"}}
        stop = Mock(return_value=True)
        steer = Mock()

        def run(*args, poll_control, **kwargs):
            self.assertTrue(poll_control(steer))
            self.matrix.message_cancel.assert_not_called()
            raise InterruptedError()

        with patch.object(bridge, "run_dsh", side_effect=run), patch.object(bridge, "sync_sessions") as sync:
            self.recover(stop)
        stop.assert_called_once_with(self.identity, steer)
        self.matrix.message_cancel.assert_called_once_with(self.identity)
        self.matrix.message_save_reply.assert_not_called()
        sync.assert_called_once_with("worker")
        notices = [call.args[1]["com.agentteams.execution"] for call in self.client.send_content.call_args_list]
        self.assertEqual([(notice["run_id"], notice["status"]) for notice in notices],
                         [("$source", "running"), ("$source", "stopped")])

    def test_recovered_history_is_context_before_an_independent_question(self):
        self.claim["resume_text"] = "今天还有别的 Issue 吗？"
        history = [{"sender": "@agent", "text": "要启动 #185 吗？", "event_id": "$old"}]
        native = self.enterContext(patch.object(bridge, "run_dsh", return_value="NO_REPLY"))
        self.enterContext(patch("worker_matrix_raw.raw_room_history", return_value=history))
        self.enterContext(patch.object(bridge, "sync_sessions"))
        self.recover()
        prompt = native.call_args.args[0]
        self.assertIn("#185", prompt)
        self.assertIn("Answer a new topic independently", prompt)
        self.assertTrue(prompt.endswith(self.claim["resume_text"]))

    def test_reminder_does_not_read_chat_history(self):
        self.native.update(body="check reminders", coordination_session="coordination-assistant:cycle",
            _task_protocol_meta={"teamharness_coordination": {"kind": "assistant_digest"}})
        native = self.enterContext(patch.object(bridge, "run_dsh", return_value="NO_REPLY"))
        history = self.enterContext(patch("worker_matrix_raw.raw_room_history", return_value=[]))
        self.enterContext(patch.object(bridge, "sync_sessions"))
        self.recover()
        history.assert_not_called()
        self.assertEqual(native.call_args.args[0], "check reminders")

    def test_verified_task_controls_do_not_replay_room_or_raw_envelope(self):
        self.native.update(body="核对最终交付", kind="text",
            _task_protocol_meta={"teamharness_coordination": {"kind": "main_task_ready"}})
        native = self.enterContext(patch.object(bridge, "run_dsh", return_value="NO_REPLY"))
        history = self.enterContext(patch("worker_matrix_raw.raw_room_history", return_value=["another agent"]))
        self.enterContext(patch.object(bridge, "sync_sessions"))
        self.recover()
        self.assertEqual(native.call_args.args[0], "核对最终交付")
        history.assert_not_called()

    def test_silent_closure_recovers_without_rerunning_the_model_or_sending_no_reply(self):
        self.native.update(body="close", _task_protocol_meta={"teamharness_coordination": {
            "kind": "main_task_ready", "id": "a" * 32}})
        native = self.enterContext(patch.object(bridge, "run_dsh", return_value="NO_REPLY"))
        self.enterContext(patch.object(bridge, "sync_sessions"))
        saved = {**self.claim, "recovery": "deliver", "saved_result": "NO_REPLY"}
        self.matrix.message_save_reply.return_value = saved
        self.matrix.recovery.request.side_effect = [{"active": True}, {"retry_queued": True}, {"reused": True}]
        with self.assertRaises(RecoveryUnavailable):
            self.recover()
        self.matrix.message_complete.assert_not_called()
        self.matrix.message_save_reply.assert_called_once_with(self.identity, "NO_REPLY")
        self.matrix.message_claim.return_value = saved
        self.recover()
        self.recover()
        self.matrix.recovery.request.assert_called_with("POST", "coordination/events/" + "a" * 32 + "/phase",
            {"action": "retry", "native_event_id": "$source", "process_id": "p"})
        self.assertEqual(self.matrix.message_complete.call_count, 2)
        self.matrix.message_cancel.assert_not_called()
        native.assert_called_once()

    def test_settled_planning_is_completed_quietly_including_delivery_recovery(self):
        self.native.update(body="规划当前任务", coordination_session="coordination-handoff:main",
            _task_protocol_meta={"teamharness_coordination": {"kind": "handoff", "id": "a" * 32}})
        native = self.enterContext(patch.object(bridge, "run_dsh", return_value="NO_REPLY"))
        self.enterContext(patch.object(bridge, "sync_sessions"))
        self.matrix.recovery.request.return_value = {"settled": True}
        self.recover()
        self.matrix.recovery.request.assert_called_once_with("POST", "coordination/events/" + "a" * 32 + "/phase",
            {"action": "begin", "native_event_id": "$source", "process_id": "p"})
        self.matrix.message_complete.assert_called_once_with(self.identity)
        identity, receipt = self.matrix.message_save_reply.call_args.args
        self.assertEqual(identity, self.identity)
        self.assertIn("$source", receipt)
        self.claim.update(recovery="deliver", saved_result=receipt)
        self.recover()
        self.assertEqual(self.matrix.message_complete.call_count, 2)
        self.matrix.message_cancel.assert_not_called()
        self.client.send_content.assert_not_called()
        native.assert_called_once()

    def test_room_encrypted_after_upload_blocks_native_file_event(self):
        from matrix_channel import MatrixClient
        native = MatrixClient("http://unused", "unused")
        native.upload_media = Mock(return_value=("mxc://hs/id", "text/plain", 2))
        native.send_content = Mock()
        with self.assertRaises(RecoveryConflict):
            native.send_file("!dm", self.workspace / "note.txt", "$source", "stable",
                before_send=Mock(side_effect=RecoveryConflict("room now requires E2EE")))
        native.upload_media.assert_called_once()
        native.send_content.assert_not_called()

    def test_stale_session_revision_prevents_inference(self):
        self.sessions.load.return_value["checkpoint_digest"] = "old"
        with patch.object(bridge, "run_dsh") as native, self.assertRaises(RecoveryConflict):
            self.recover()
        native.assert_not_called()

    def test_managed_loop_consumes_shared_pending_with_no_new_native_timeline(self):
        self.check_managed_pending("message")

    def test_managed_loop_skips_unavailable_retained_input_and_dispatches_healthy(self):
        self.check_managed_pending("message", missing_retained_input=True)

    def test_managed_loop_dispatches_after_incomplete_history(self):
        self.check_managed_pending("message", boundary=True)

    def test_backfilled_coordination_control_uses_controller_redelivery(self):
        self.event["input"]["content"]["org.agentteams.coordination"] = {}
        packet = {"text": "Review submission", "session_id": "coordination-submission:id",
                  "meta": {"teamharness_coordination": {"kind": "task_submitted", "id": "a" * 32, "task_id": "T"}}}
        with patch("task_coordination.notification", return_value=packet):
            self.check_managed_pending("control")

    def test_managed_registration_failure_keeps_loop_alive_for_retry(self):
        self.check_managed_pending("message", registration_failures=1)

    def check_managed_pending(self, stored_intent, registration_failures=0, *, boundary=False, missing_retained_input=False):
        self.matrix.start.side_effect = [OSError("Controller unavailable")] * registration_failures + [None]
        self.matrix.message.return_value = {"recovery": "resume"}
        runtime = self.workspace / "runtime.yaml"
        runtime.write_text("member:\n  matrixUserId: '@agent'\n  personalRoomId: '!dm'\n")
        stop, order = threading.Event(), []
        rec = Mock(process="p")
        rec.discover.side_effect = lambda: order.append("discover") or {"tasks":[]}
        self.client.request.return_value = {"joined_rooms": ["!dm", "!unwatched", "!idle"]}
        self.matrix.pending.return_value = [{**self.event, "intent":stored_intent}]
        retained_reads = []
        if missing_retained_input:
            from worker_matrix_state import WorkerMatrix
            def load_retained(method, path):
                retained_reads.append(path)
                self.assertEqual(method, "GET")
                if path.endswith("/missing-key"):
                    raise RecoveryUnavailable("unreadable object fixture")
                return {**self.event, "intent": stored_intent}
            self.matrix.recovery.request.side_effect = load_retained
            self.matrix.read_batch.return_value = {}  # Legacy snapshot without batch support.
            self.matrix.pending.side_effect = lambda snapshot, **kw: WorkerMatrix.pending(self.matrix, snapshot, **kw)
        def receiver(matrix, client, own, classify, observe, *, event_types, leader_intake):
            self.assertEqual(event_types, ("m.room.message", "org.agentteams.coordination"))
            def poll(_):
                if "sync" in order:
                    stop.set()
                order.append("sync")
                self.assertEqual(observe({"rooms": {}}), {"!dm", "!unwatched", "!idle"})
                self.assertEqual(classify("!unwatched", self.event["input"] | {"event_id": "$followup", "content": {"msgtype": "m.text", "body": "@agent status?", "m.mentions": {"user_ids": ["@agent"]}}}), ("message", None))
                gap = {"gaps": ["g"], "backfill": {"g": {"from_token": "old", "boundary": True}}} if boundary else {}
                keys = ["missing-key", "key"] if missing_retained_input else ["key"]
                return {"state": {"rooms": {"!dm": gap}, "pending": keys}}, {}
            return Mock(poll=poll)
        def redeliver(method, route, body):
            self.assertEqual((method, route), ("POST", "coordination/events/" + "a" * 32 + "/phase"))
            self.assertEqual(body, {"action": "retry", "native_event_id": "$source", "process_id": "p"})
            order.append("redelivery")
            stop.set()
            return {"retry_queued": True}
        rec.request.side_effect = redeliver
        def tasks(*args, on_scan, **kwargs):
            order.append("claim")
            on_scan()
        def handle_message(_client, _matrix, _sessions, source, *_args, **_kwargs):
            self.assertEqual(source["_history_incomplete"], boundary)
            order.append("message")
            stop.set()
        traced_deferrals = []
        def trace(event, **fields):
            order.append(event)
            if event == "matrix.pending_input_deferred":
                traced_deferrals.append(fields)
        with patch.dict(os.environ, {"AGENTTEAMS_MATRIX_DOMAIN":"hs"}), patch("task_recovery.Recovery", return_value=rec), \
                patch("task_coordination.controller_json", return_value={"taskId": "completed-task", "status": "completed"}) as lookup, \
                patch("worker_matrix_state.WorkerMatrix", return_value=self.matrix), patch("worker_matrix_raw.RawWorkerSync", side_effect=receiver), \
                patch.object(bridge, "refresh_runtime_config"), patch.object(bridge.subprocess, "run"), \
                patch("worker_handoff.recovery_scanned", side_effect=lambda: order.append("scanned")), \
                patch.object(bridge, "trace_event", side_effect=trace), \
                patch.object(bridge, "recover_tasks", side_effect=tasks), patch.object(bridge, "direct_member", return_value=False), \
                patch.object(bridge, "recover_message", side_effect=handle_message):
            bridge.run_managed_worker(self.client, "agent", runtime, self.workspace, 10, "@agent", stop)
        self.assertFalse(any("%21idle" in call.args[1] for call in self.client.request.call_args_list))
        self.assertFalse(any("%21idle" in call.args[0] for call in lookup.call_args_list))
        self.assertEqual(self.matrix.start.call_count, 1 + registration_failures)
        if stored_intent == "control":
            self.assertEqual(order, ["matrix.failed"] * registration_failures + ["discover", "sync", "redelivery", "scanned", "runtime.ready"])
        else:
            progression = [event for event in order if event != "matrix.pending_input_deferred"]
            self.assertEqual(progression[:registration_failures + 4],
                             ["matrix.failed"] * registration_failures + ["discover", "sync", "scanned", "runtime.ready"])
            self.assertEqual(order.count("message"), 1)
        if missing_retained_input:
            self.assertIn({"source_key": "missing-key", "reason": "retained_input_unavailable"}, traced_deferrals)
            self.assertTrue(all(set(details) == {"source_key", "reason"} for details in traced_deferrals))
            self.assertEqual(retained_reads[:2], ["runtime/matrix/events/missing-key", "runtime/matrix/events/key"])
        self.assertFalse((self.workspace / "matrix-bridge-state.json").exists())

    def test_new_authorized_direct_room_is_joined_and_watched(self):
        rooms = {"!known": "team"}
        transport = {"dm": {"policy": "allowlist", "allowFrom": ["@owner"]}}
        invite = lambda sender: {"invite_state": {"events": [{
            "type": "m.room.member", "state_key": "@agent", "sender": sender,
            "content": {"membership": "invite", "is_direct": True}}]}}
        payload = {"rooms": {"invite": {"!new": invite("@owner"), "!untrusted": invite("@other")}}}
        def request(method, path, *args):
            if path.endswith("/joined_rooms"):
                return {"joined_rooms": ["!known", "!new", "!group", "!untrusted"]}
            if path.endswith("/joined_members"):
                members = ["@agent", "@owner"] if "%21new/" in path else ["@agent", "@other", "@owner"]
                return {"joined": {user: {} for user in members}}
            return {}
        self.client.request.side_effect = request
        watched = bridge.managed_rooms(self.client, payload, rooms, "@agent", transport)
        self.assertEqual(watched, {"!known", "!new", "!group", "!untrusted"})
        self.assertNotIn("!group", rooms)
        self.assertNotIn("!untrusted", rooms)
        self.assertEqual(rooms["!new"], "personal")
        self.client.request.assert_any_call("POST", "/_matrix/client/v3/join/%21new", {})
        self.assertFalse(any("%21untrusted" in call.args[1] and call.args[0] == "POST"
                             for call in self.client.request.call_args_list))

    def test_disabled_direct_policy_does_not_discover_rooms(self):
        self.client.request.return_value = {"joined_rooms": ["!new"]}
        self.assertEqual(bridge.managed_rooms(self.client, {}, {}, "@agent", {"dm": {"policy": "disabled"}}), {"!new"})
