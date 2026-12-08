"""Place the workspace prompt in the packaged DSH provider's outgoing request."""

from pathlib import Path
import sys


provider = Path(sys.argv[1]) / 'node_modules/@deepseek-ai/dsh-llm-deepseek/lib/index.js'
source = provider.read_text()
boundary = 'const payload = JSON.stringify(body);'
if source.count(boundary) != 1:
    raise SystemExit('Revalidate the packaged DSH workspace prompt request boundary')
provider.write_text(source.replace(boundary, '''const workspacePrompt = globalThis[Symbol.for('agentteams.workspace-prompt')];
            if (workspacePrompt !== undefined) {
                const slot = '[AgentTeams workspace prompt slot]';
                body.messages = body.messages.map(message => message.role === 'system' && typeof message.content === 'string'
                    ? {...message, content: message.content.replace(slot, () => workspacePrompt)} : message);
            }
            ''' + boundary))
