"""Stage large MCP tool results as workspace files for the DSH worker.

Keep typed HTTP responses and confirmed pre-dispatch session refusals distinct
from an ambiguous connection loss when recording Core receipts.
"""
import sys
from pathlib import Path

path = Path(sys.argv[1]) / "node_modules/@deepseek-ai/dsh-mcp-client/lib/index.js"
source = path.read_text()

# The supervisor still reconnects, but Core owns any retry after it records
# the refused attempt. Never issue a second request under the same receipt.
retry = 'return await sendAgain(tool.name, error, args, execution, opts.toolCallTimeoutMs);'
refusal = 'throw error; // AgentTeams owns the retry'
if source.count(retry) == 1:
    source = source.replace(retry, refusal)
else:
    assert source.count(refusal) == 1, "Revalidate the native MCP retry boundary"

if "function stageMcpFiles(" in source:
    assert 'super(SESSION_EXPIRED_NOT_RUN, "MCP_SESSION_EXPIRED");' in source
    assert 'error.status >= 400 ? "MCP_HTTP_ERROR"' in source
    path.write_text(source)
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

# DSH collapses both cases into codes shared with ambiguous transport failures.
for old, new in [
    ('super(SESSION_EXPIRED_NOT_RUN, "MCP_SERVER_UNAVAILABLE");',
     'super(SESSION_EXPIRED_NOT_RUN, "MCP_SESSION_EXPIRED");'),
    ('code = SDK_ERROR_CODES[error.code] ?? code;',
     'code = error instanceof SdkHttpError && error.status >= 400 ? "MCP_HTTP_ERROR" : SDK_ERROR_CODES[error.code] ?? code;'),
]:
    assert source.count(old) == 1, "Revalidate the DSH MCP error classification"
    source = source.replace(old, new)
path.write_text(source)
