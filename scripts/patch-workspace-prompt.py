"""Place the workspace prompt in the packaged DSH provider outgoing request."""

from pathlib import Path
import sys

provider = Path(sys.argv[1]) / "node_modules/@deepseek-ai/dsh-llm-deepseek/lib/index.js"
source = provider.read_text()

if "agentteams.workspace-prompt" in source:
    print("workspace prompt hook already present")
    sys.exit(0)

boundary = "async function prepareRequestExtensions(body, options, prepare, onOmitted, onUnaccepted) {"
if source.count(boundary) != 1:
    raise SystemExit("Revalidate the packaged DSH workspace prompt request boundary")

inject = boundary + """
\tconst workspacePrompt = globalThis[Symbol.for("agentteams.workspace-prompt")];
\tif (workspacePrompt !== undefined) {
\t\tconst slot = "[AgentTeams workspace prompt slot]";
\t\tif (typeof body.system === "string") {
\t\t\tbody.system = body.system.replaceAll(slot, () => workspacePrompt);
\t\t}
\t\tif (Array.isArray(body.messages)) {
\t\t\tbody.messages = body.messages.map(message => {
\t\t\t\tif (message.role !== "system") return message;
\t\t\t\tif (typeof message.content === "string") {
\t\t\t\t\treturn { ...message, content: message.content.replaceAll(slot, () => workspacePrompt) };
\t\t\t\t}
\t\t\t\tif (Array.isArray(message.content)) {
\t\t\t\t\treturn { ...message, content: message.content.map(block =>
\t\t\t\t\t\tblock && block.type === "text" && typeof block.text === "string"
\t\t\t\t\t\t\t? { ...block, text: block.text.replaceAll(slot, () => workspacePrompt) } : block) };
\t\t\t\t}
\t\t\t\treturn message;
\t\t\t});
\t\t}
\t}
"""
source = source.replace(boundary, inject, 1)
provider.write_text(source)
