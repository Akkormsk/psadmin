"""Resolve offline test scope for an exact single-commit integration."""
import argparse
import re
import subprocess
from pathlib import PurePosixPath


def git(*args, **kwargs):
    return subprocess.check_output(["git", *args], text=True, **kwargs).strip()


def parents(commit):
    return git("rev-list", "--parents", "-n", "1", commit).split()[1:]


def tracked(commit, path):
    return git("ls-tree", commit, "--", path).startswith(("100644 ", "100755 "))


def select(candidate, base):
    full = {"mode": "full", "base": "", "django": "", "node": "", "node_check": "", "python": ""}
    if not re.fullmatch(r"[0-9a-f]{40}", base) or base == "0" * 40:
        return full, "No verified integration base"
    ps = parents(candidate)
    if not ps or ps[0] != base or len(ps) > 2:
        return full, "Not a single integration against supplied base"
    source = candidate
    if len(ps) == 2:
        source = ps[1]
        if parents(source) != [base] or git("rev-parse", source + "^{tree}") != git("rev-parse", candidate + "^{tree}"):
            return full, "Merged tree or feature base differs"
    trailers = git("interpret-trailers", "--parse", input=git("show", "-s", "--format=%B", source))
    scopes = [line.partition(":")[2].strip() for line in trailers.splitlines()
              if line.partition(":")[0].lower() == "test-scope"]
    if len(scopes) != 1 or scopes[0] == "full":
        return full, "No unique targeted scope"
    selected = {key: [] for key in ("django", "node", "node_check", "python")}
    for token in scopes[0].split():
        kind, sep, value = token.partition(":")
        kind = kind.replace("-", "_")
        if not sep or kind not in selected:
            return full, "Unrecognized test selector"
        if kind in {"django", "python"}:
            if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", value, flags=re.ASCII):
                return full, "Invalid test label"
            parts = value.split(".")
            modules = [parts[:end] for end in range(2, len(parts) + 1)
                       if parts[end - 1] == "tests" or parts[end - 1].startswith("test_")]
            if not any(tracked(candidate, "/".join(module) + suffix)
                       for module in modules for suffix in (".py", "/__init__.py")):
                return full, "Test module is not tracked"
        else:
            path = PurePosixPath(value)
            if (not re.fullmatch(r"[A-Za-z0-9_./-]+", value) or value.startswith("-")
                    or path.is_absolute() or ".." in path.parts or str(path) != value
                    or path.suffix not in {".js", ".cjs", ".mjs"} or not tracked(candidate, value)):
                return full, "Invalid JavaScript test path"
        if value not in selected[kind]:
            selected[kind].append(value)
    if not any(selected.values()):
        return full, "Empty test scope"
    return {"mode": "targeted", "base": base, **{k: " ".join(v) for k, v in selected.items()}}, "Explicit scope matches candidate tree"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    scope, reason = select(git("rev-parse", "HEAD"), args.base)
    print(f"Test scope: {scope['mode']}: {reason}")
    with open(args.output, "a", encoding="utf-8") as out:
        for key, value in scope.items():
            print(f"{key}={value}", file=out)
            if value and key != "base":
                print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
