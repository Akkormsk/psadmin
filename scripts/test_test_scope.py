"""Offline regression tests for the scope selector."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.test_scope import select


class ScopeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "CI")
        self.git("config", "user.email", "ci@example.test")
        for path in ("app/test_logic.py", "static/test.js"):
            p = self.root / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# fixture\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Base")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args, **kw):
        return subprocess.check_output(["git", "-C", str(self.root), *args], text=True, **kw).strip()

    def commit(self, message):
        self.git("commit", "--allow-empty", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def resolve(self, candidate, base=None):
        with patch("scripts.test_scope.git", side_effect=self.git):
            return select(candidate, self.base if base is None else base)[0]

    def test_valid_single_commit_and_exact_merge(self):
        self.git("checkout", "-qb", "feature")
        head = self.commit("Fix\n\nTest-Scope: django:app.test_logic.TestCase.test_x node-check:static/test.js")
        scope = self.resolve(head)
        self.assertEqual(scope["mode"], "targeted")
        self.assertEqual(scope["django"], "app.test_logic.TestCase.test_x")
        self.assertEqual(scope["node_check"], "static/test.js")
        self.git("checkout", "-qb", "integration", self.base)
        self.git("merge", "--no-ff", "-qm", "Merge feature", head)
        self.assertEqual(self.resolve(self.git("rev-parse", "HEAD")), scope)

    def test_invalid_or_missing_scope_is_full(self):
        for trailer in ("", "Test-Scope: full", "Test-Scope: ", "Test-Scope: django:app.test_missing",
                        "Test-Scope: django:app.test_logic;echo", "Test-Scope: node:../bad.js",
                        "Test-Scope: django:app.test_logic\nTest-Scope: node:static/test.js"):
            self.git("reset", "--hard", self.base)
            head = self.commit("Fix\n\n" + trailer)
            self.assertEqual(self.resolve(head)["mode"], "full", trailer)

    def test_multiple_commits_or_modified_merge_is_full(self):
        self.git("checkout", "-qb", "feature")
        first = self.commit("First\n\nTest-Scope: django:app.test_logic")
        second = self.commit("Second\n\nTest-Scope: django:app.test_logic")
        self.assertEqual(self.resolve(second)["mode"], "full")
        self.assertEqual(self.resolve(first, "")["mode"], "full")
        self.git("checkout", "-qb", "integration", self.base)
        self.git("merge", "--no-ff", "--no-commit", first)
        (self.root / "static/test.js").write_text("// merge-only change\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Modified merge")
        self.assertEqual(self.resolve(self.git("rev-parse", "HEAD"))["mode"], "full")


if __name__ == "__main__":
    unittest.main()
