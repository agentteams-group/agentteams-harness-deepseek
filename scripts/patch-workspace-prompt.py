"""Place the workspace prompt in the packaged DSH provider outgoing request."""

from pathlib import Path
import sys

packages = Path(sys.argv[1]) / "node_modules/@deepseek-ai"
# Gateway routes use pi-ai. Replace the placeholder in its private outbound
# context, without putting the workspace prompt in the native session log.
gateway = packages / "dsh-llm-pi-ai/lib/index.js"
source = gateway.read_text()
if "agentteams.workspace-prompt" not in source:
    entry = "function piContext(systemPrompt, options, messages) {"
    if source.count(entry) != 1:
        raise SystemExit("Revalidate the pi-ai workspace prompt conversion")
    source = source.replace(entry, entry + """
    const prompt = globalThis[Symbol.for("agentteams.workspace-prompt")];
    if (prompt !== undefined) {
        const fill = text => typeof text === "string"
            ? text.replaceAll("[AgentTeams workspace prompt slot]", () => prompt) : text;
        systemPrompt = fill(systemPrompt);
        messages = messages.map(message => message.role === "system"
            ? { ...message, content: fill(message.content) } : message);
    }
""")
    gateway.write_text(source)

provider = packages / "dsh-llm-deepseek/lib/index.js"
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
