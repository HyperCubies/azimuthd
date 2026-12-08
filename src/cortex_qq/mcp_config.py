"""Read the MCP configuration shared by native QQ backends."""

import json
from pathlib import Path


def read_mcp_config(path: Path):
    text = path.read_text(encoding='utf-8')
    # AGY first-run migration can leave an empty MCP file when no servers
    # are configured. Nonblank corruption must still surface to the caller.
    return json.loads(text) if text.strip() else {}
