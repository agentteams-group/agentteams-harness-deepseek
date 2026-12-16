"""Serve one DSH turn. Reuse imports, never cache ownership or task responses."""
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path

import task_recovery_rpc


def dispatch(request):
    if "rpc" in request:
        return task_recovery_rpc.execute(request["rpc"])

    payload = request["context"]
    if payload["operation"] not in ("sources", "room_context", "schema"):
        raise ValueError("Expected a Task context read")
    for name in ("traceparent", "tracestate", "baggage"):
        key = "AT_OTEL_" + name.upper()
        value = request["carrier"].get(name)
        if value:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)
    import task_native
    return task_native.invoke(payload)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(os.environ["AGENTTEAMS_PLUGIN_DIR"]) / "mcp/common"))
    for line in sys.stdin:
        with redirect_stdout(sys.stderr):
            try:
                response = {"value": dispatch(json.loads(line))}
            except (ValueError, TypeError, KeyError, OSError) as error:
                response = {"error": str(error)[:2048]}
        print(json.dumps(response), flush=True)
