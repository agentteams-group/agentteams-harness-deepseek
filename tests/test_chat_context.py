import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from matrix_bridge import BridgeState, context_control, context_path


class ContextTests(unittest.TestCase):
    def test_session_binding_and_control(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"DSH_HOME": tmp}):
            state = BridgeState.load(Path(tmp) / "state")
            room = "!test:room"
            state.mark_session_ready(room)
            session = state.session_for(room)[0]
            control = context_control(state, Path(tmp), "agent")
            if not control:
                self.skipTest("pinned Core predates context transport")
            self.assertEqual(control.request(room, "get")["status"], "unavailable")
            context_path(room).write_text(json.dumps({"session": session, "used_tokens": 780,
                "window_tokens": 1200, "read_only": False}))
            self.assertEqual(control.request(room, "get")["used_tokens"], 780)
            with patch("matrix_bridge.run_dsh", return_value="COMPACTED") as native, patch("matrix_bridge.sync_sessions") as save:
                with control.turn(room):
                    self.assertEqual(control.request(room, "compact")["status"], "queued")
                    native.assert_not_called()
                with control.turn(room):
                    self.assertTrue(native.call_args.kwargs["compact"])
                    self.assertEqual(native.call_args.kwargs["session_id"], session)
                    save.assert_called_once_with("agent")
            managed = context_control(None, Path(tmp), "agent")
            self.assertTrue(managed.request(room, "get")["read_only"])
            self.assertEqual(managed.request(room, "compact")["status"], "unsupported")
            self.assertEqual(control.request("!other:room", "compact")["status"], "unavailable")
