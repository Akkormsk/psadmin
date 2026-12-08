#!/usr/bin/env python3
"""Read-only inventory of agent-era references in every tracked source/config file.

No Django imports, server access, model calls, secrets or DB access.
Names of files alone do not establish whether they implement agent policy or
shared business behavior; review those boundaries before moving a module.
"""
from pathlib import Path
import re
import subprocess

TOKENS = (
    "assistant_agent", "assistant_tools", "assistant_read", "assistant_mcp",
    "assistant_mcp_http", "assistant_action_requests", "assistant_capabilities",
    "assistant_conversations", "assistant_board_access", "assistant_ui",
    "assistant_external", "assistant_coverage", "assistant_protocol",
    "assistant-cycle", "openai_functions", "dialogue_history",
    "assistant_test_access", "assistant-format", "agent_run", "agent_memory",
)
ROOT = Path(__file__).resolve().parents[1]
TEXT_SUFFIXES = {".py", ".md", ".yml", ".yaml", ".html", ".js", ".cjs",
                 ".sh", ".json", ".toml", ".txt", ".ini", ".cfg", ".css"}


def inventory():
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    results = {token: [] for token in TOKENS}
    count = 0
    for path in tracked:
        if not path or path == "scripts/audit_agent_boundaries.py":
            continue
        p = ROOT / path
        if p.suffix not in TEXT_SUFFIXES and p.name not in {"Dockerfile", "Caddyfile"}:
            continue
        if not p.is_file():
            continue
        source = p.read_text(encoding="utf-8", errors="replace")
        count += 1
        for token in TOKENS:
            if token in path or token in source:
                # Avoid printing source snippets or business data.
                results[token].append(path)
    print(f"Scanned {count} tracked text files.")
    for token, paths in results.items():
        print(f"BOUNDARY {token}: {len(paths)}")
        for path in paths:
            print(f"  {path}")


if __name__ == "__main__":
    inventory()
