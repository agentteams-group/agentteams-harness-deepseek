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
\tif (workspacePrompt !== undefined && Array.isArray(body.messages)) {
\t\tconst slot = "[AgentTeams workspace prompt slot]";
\t\tbody.messages = body.messages.map(message => message.role === "system" && typeof message.content === "string"
\t\t\t? { ...message, content: message.content.replace(slot, () => workspacePrompt) } : message);
\t}
"""
source = source.replace(boundary, inject, 1)
provider.write_text(source)
