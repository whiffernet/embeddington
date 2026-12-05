"""Standalone MCP handshake check, run by the server's own `.mcp-venv` interpreter.

Usage: `<.mcp-venv>/bin/python mcp_smoke.py <path to mcp/server.py>`

It starts the server over stdio exactly as a real client does, performs the legacy
`initialize` handshake, lists the tools, and prints `{"tools": [...]}` on stdout. Exit 0
on success; exit 1 with the reason on stderr otherwise.

This file runs where the repo package is NOT installed, so it may import only the
standard library and fastmcp, never `installer.*`.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

# Bounds a hung server so it cannot hang the update; the caller's timeout is the backstop.
HANDSHAKE_TIMEOUT = 45

# Declared as our client name so the server does not record this check as a real client.
# Must equal installer.mcp_clients.SMOKE_CLIENT_NAME (pinned by a test).
CLIENT_NAME = "embeddington-smoke"


async def _list_tools(server: Path) -> list[str]:
    """Connect to the server over stdio and return its tool names.

    The full environment and the repo root as cwd are passed explicitly: the stdio
    transport otherwise forwards only a safe subset of env, which would drop
    EMBEDDINGTON_LIMITED_MODE before it reached the server.
    """
    from fastmcp import Client
    from fastmcp.client.transports import PythonStdioTransport
    from mcp.types import Implementation

    transport = PythonStdioTransport(
        str(server),
        env=dict(os.environ),
        cwd=str(server.parent.parent),
        python_cmd=sys.executable,
        keep_alive=False,
    )
    info = Implementation(name=CLIENT_NAME, version="0")
    try:
        # The legacy initialize handshake is what real Claude clients use.
        client = Client(transport, client_info=info, mode="legacy")
    except TypeError:  # an older fastmcp has no handshake modes; it only speaks legacy
        client = Client(transport, client_info=info)
    async with client:
        return [tool.name for tool in await client.list_tools()]


def main(argv: list[str]) -> int:
    """Run the check.

    Args:
        argv: `[path to server.py]`.

    Returns:
        0 when the tool list was read, 1 on any failure.
    """
    if len(argv) != 1:
        print("usage: mcp_smoke.py <path to server.py>", file=sys.stderr)
        return 1
    try:
        names = asyncio.run(asyncio.wait_for(_list_tools(Path(argv[0])), HANDSHAKE_TIMEOUT))
    except Exception as exc:  # noqa: BLE001 - the whole point is to report any failure
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"tools": sorted(names)}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
