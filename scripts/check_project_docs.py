"""Fast documentation check; no Django or AI required."""
import argparse
import posixpath
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX = "docs/psadmin_protocol.md"
RULES = ("AGENTS.md", ".github/copilot-instructions.md",
         ".agents/skills/project-start/SKILL.md", ".agents/skills/project-cleanup/SKILL.md")
# Runtime and historical material, not development instructions.
SERVICE_MD = {
    "deploy/vds/hermes_profile/SOUL.md", "legacy_agent/README.md",
    "legacy_agent/archive/docs/handoffs/assistant-cycle.md",
    "legacy_agent/archive/docs/protocols/assistant-cycle.md",
    "legacy_agent/archive/docs/protocols/assistant.md",
}
# Existing migration debt only: never add new flat protocols or handoffs here.
TRANSITION = {
    "docs/protocols/calculation_v2.md",
    "docs/protocols/catalog_cascade.md",
    "docs/protocols/eat.md",
    "docs/protocols/eis.md",
    "docs/protocols/incoming.md",
    "docs/protocols/intake.md",
    "docs/protocols/orders.md",
    "docs/protocols/production-release.md",
    "docs/protocols/production.md",
    "docs/protocols/tender-data.md",
    "docs/protocols/tender-ui.md",
    "docs/protocols/tender_history.md",
    "docs/protocols/workboards.md",
    "docs/handoffs/feature/document-route-reliability.md",
    "docs/handoffs/feature/release-followup.md",
    "docs/handoffs/feature/workboards.md",
    "docs/handoffs/test-server.md",
}
LINK = re.compile(r"!?\[[^\]\n]*\]\(([^)\s]+)(?:\s+[\"'][^)]*[\"'])?\)")
PROTOCOL = re.compile(r"docs/protocols/[a-z][a-z0-9-]*/protocol\.md$")
WORK = re.compile(r"docs/protocols/[a-z][a-z0-9-]*/work\.md$")


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def tracked():
    return {p.decode() for p in git("ls-files", "-z").split(b"\0") if p}


def links(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    for raw in LINK.findall(text):
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw) or raw.startswith(("#", "//")):
            continue
        target = raw.split("#", 1)[0]
        if target:
            yield posixpath.normpath(posixpath.join(posixpath.dirname(path), target))


def check(paths, active_branches=None):
    errors = []
    mandatory = set(RULES) | {INDEX}
    for p in sorted(mandatory - paths):
        errors.append(f"Missing required file: {p}")
    if INDEX not in paths:
        return errors
    registered = set(links(INDEX))
    for p in sorted(paths):
        if not p.lower().endswith(".md") or p in mandatory | SERVICE_MD:
            continue
        if p in TRANSITION or PROTOCOL.fullmatch(p) or WORK.fullmatch(p):
            if p not in registered:
                errors.append(f"Not registered in {INDEX}: {p}")
        else:
            errors.append(f"Unapproved Markdown path: {p}")
        if WORK.fullmatch(p):
            protocol = p.rsplit("/", 1)[0] + "/protocol.md"
            if protocol not in registered:
                errors.append(f"Work file without registered protocol: {p}")
            match = re.search(r"^Ветка:\s*(\S+)\s*$", (ROOT / p).read_text(encoding="utf-8"), re.M)
            if not match:
                errors.append(f"Work file without branch: {p}")
            elif active_branches is not None and match.group(1) not in active_branches:
                errors.append(f"Work file refers to missing branch: {p} -> {match.group(1)}")
    checked = mandatory | {p for p in registered if PROTOCOL.fullmatch(p) or WORK.fullmatch(p)}
    for p in sorted(checked & paths):
        for dest in links(p):
            if dest not in paths and not any(x.startswith(dest.rstrip("/") + "/") for x in paths):
                errors.append(f"Broken local link: {p} -> {dest}")
    for p in sorted(registered):
        if p not in paths and not any(x.startswith(p.rstrip("/") + "/") for x in paths):
            errors.append(f"Broken index link: {p}")
    # Existing transitional documents need semantic review before stricter link checks.
    return errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate")
    parser.add_argument("--baseline")
    parser.add_argument("--check-remote-branches", action="store_true")
    args = parser.parse_args()
    branches = None
    if args.check_remote_branches:
        branches = {line.split("/", 3)[-1] for line in git("for-each-ref", "--format=%(refname)", "refs/remotes/origin/").decode().splitlines()}
    paths = tracked()
    errors = check(paths, branches)
    if args.candidate and args.baseline:
        for path in RULES:
            try:
                if git("show", f"{args.candidate}:{path}") != git("show", f"{args.baseline}:{path}"):
                    errors.append(f"Stale shared rules: {path}; synchronize from test-server")
            except subprocess.CalledProcessError:
                errors.append(f"Missing shared rules on candidate or baseline: {path}")
    if errors:
        print("\n".join(errors))
        return 1
    print("Project documentation structure OK; semantic review remains mandatory.")
    remaining = TRANSITION & paths
    if remaining:
        print(f"{len(remaining)} registered transition documents remain.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
