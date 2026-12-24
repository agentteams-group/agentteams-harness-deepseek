"""Stream a synthetic model turn using DSH's Messages API."""
import json


def stream_turn(handler, model, *, text=None, thinking=None, tool=None, truncated=False):
    def emit(kind, **payload):
        data = json.dumps({"type": kind, **payload})
        handler.wfile.write(f"event: {kind}\ndata: {data}\n\n".encode())

    emit("message_start", message={
        "id": "msg-fixture", "type": "message", "role": "assistant", "model": model,
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 11, "cache_read_input_tokens": 3, "output_tokens": 0},
    })
    blocks = []
    if thinking:
        blocks.append(({"type": "thinking", "thinking": ""}, {"type": "thinking_delta", "thinking": thinking}))
    if text:
        blocks.append(({"type": "text", "text": ""}, {"type": "text_delta", "text": text}))
    if tool:
        call_id, name, args = tool
        blocks.append(({"type": "tool_use", "id": call_id, "name": name, "input": {}},
                       {"type": "input_json_delta", "partial_json": json.dumps(args)}))
    for index, (start, delta) in enumerate(blocks):
        emit("content_block_start", index=index, content_block=start)
        emit("content_block_delta", index=index, delta=delta)
        emit("content_block_stop", index=index)
    reason = "max_tokens" if truncated else "tool_use" if tool else "end_turn"
    emit("message_delta", delta={"stop_reason": reason, "stop_sequence": None}, usage={"output_tokens": 5})
    emit("message_stop")
