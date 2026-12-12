"""Stage large MCP tool results as workspace files for the DSH worker.

DSH 0.3.0 resolves terminal MCP errors and HTTP failures natively (McpToolError),
so this patch only re-anchors the AgentTeams file staging hook onto the new
executor shape.
"""
import sys
from pathlib import Path

path = Path(sys.argv[1]) / "node_modules/@deepseek-ai/dsh-mcp-client/lib/index.js"
source = path.read_text()

if "function stageMcpFiles(" in source:
    print("mcp file staging already present")
    sys.exit(0)

entry = "function createExecutor(ctx, options, projections) {"
assert source.count(entry) == 1, "Revalidate the native MCP executor boundary"

stage = """function stageMcpFiles(result) {
    const scratchDirectory = process.env.AGENTTEAMS_MCP_SCRATCH_DIRECTORY;
    if (!scratchDirectory || !result.content?.some(block => block &&
        (block.data || block.resource?.blob || block.text?.length > 65536))) return result;
    const run = spawnSync("python3", ["/opt/agentteams/scripts/lib/mcp_local_files.py"], {
        input: JSON.stringify({ message: { result }, scratchDirectory }),
        encoding: "utf8",
        maxBuffer: 8 * 1024 * 1024,
        timeout: 15000,
    });
    if (run.status !== 0) {
        return { isError: true, content: [{ type: "text", text: JSON.stringify({
            error: "mcp_file_staging_failed",
            upstreamCompleted: true,
            summary: "Could not stage the returned MCP file. Do not automatically replay the tool.",
        }) }] };
    }
    return JSON.parse(run.stdout).result;
}

"""
source = source.replace(entry, stage + entry)

if 'import { spawnSync } from "node:child_process";' not in source:
    source = 'import { spawnSync } from "node:child_process";\n' + source

call = 'const parsed = specTypeSchemas.CallToolResult["~standard"].validate(await options.call(argsObj, exec));'
assert source.count(call) == 1, "Revalidate the native MCP tool result conversion"
source = source.replace(call, 'const parsed = specTypeSchemas.CallToolResult["~standard"].validate(stageMcpFiles(await options.call(argsObj, exec)));')

path.write_text(source)
