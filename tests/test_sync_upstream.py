#!/usr/bin/env python3
"""Isolated tests for sync_upstream.py: local bare repositories, no network."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "sync_upstream.py")
ALLOWED = [
    ".github/ci/go-race.py",
    ".github/workflows/pr-verify.md",
    ".github/workflows/pr-verify.yml",
]
ALLOWLIST_TEXT = (
    "# Fork-only CI paths. One exact repository-relative path per line.\n"
    + "\n".join(ALLOWED)
    + "\n"
)


def git(*args, cwd=None, check=True):
    env = dict(os.environ)
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, env=env
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            "git %s failed in %s: %s%s"
            % (" ".join(args), cwd, proc.stdout, proc.stderr)
        )
    return proc


class Fixture:
    """One upstream bare repo, one origin bare repo and their worktrees."""

    def __init__(self, root):
        self.root = root
        self.upstream_bare = os.path.join(root, "upstream.git")
        self.origin_bare = os.path.join(root, "origin.git")
        self.allowlist = os.path.join(root, "allowlist.txt")
        self.receipt = os.path.join(root, "receipt.json")
        self.workdir = os.path.join(root, "sync-work")
        with open(self.allowlist, "w", encoding="utf-8") as handle:
            handle.write(ALLOWLIST_TEXT)
        git("init", "-q", "-b", "main", os.path.join(root, "upstream-work"))
        git("init", "-q", "--bare", self.upstream_bare)
        git("init", "-q", "--bare", self.origin_bare)
        self.upstream_work = os.path.join(root, "upstream-work")
        self.write(self.upstream_work, {"README.md": "base\n"})
        self.commit(self.upstream_work, "base")
        self.push(self.upstream_work, self.upstream_bare)
        self.origin_work = os.path.join(root, "origin-work")
        git("clone", "-q", "-b", "main", self.upstream_bare, self.origin_work)
        self.push(self.origin_work, self.origin_bare)

    @staticmethod
    def write(worktree, files):
        for name, content in files.items():
            path = os.path.join(worktree, name)
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write(content)

    def commit(self, worktree, message):
        git("add", "-A", cwd=worktree)
        git("commit", "-q", "-m", message, cwd=worktree)

    def push(self, worktree, bare):
        git("push", "-q", bare, "main:refs/heads/main", cwd=worktree)

    def head(self, bare):
        return git("rev-parse", "refs/heads/main", cwd=bare).stdout.strip()

    def parents(self, bare, sha):
        lines = git("cat-file", "-p", sha, cwd=bare).stdout.splitlines()
        return [line.split()[1] for line in lines if line.startswith("parent ")]

    def run(self):
        return subprocess.run(
            [
                sys.executable,
                SCRIPT,
                "--origin-url", self.origin_bare,
                "--upstream-url", self.upstream_bare,
                "--allowlist", self.allowlist,
                "--workdir", self.workdir,
                "--receipt", self.receipt,
            ],
            capture_output=True,
            text=True,
        )

    def read_receipt(self):
        with open(self.receipt, encoding="utf-8") as handle:
            return json.load(handle)


class SyncUpstreamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fixture = Fixture(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def assert_synced(self, result):
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def assert_refused(self, result, needle):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("refused", result.stderr)
        self.assertIn(needle, result.stderr)
        self.assertFalse(
            os.path.exists(self.fixture.receipt),
            "a refused sync must not leave a verified receipt",
        )

    def test_equal_trees_report_already_synced(self):
        before = self.fixture.head(self.fixture.origin_bare)
        result = self.fixture.run()
        self.assert_synced(result)
        self.assertEqual(self.fixture.head(self.fixture.origin_bare), before)
        receipt = self.fixture.read_receipt()
        self.assertTrue(receipt["verified"])
        self.assertEqual(receipt["action"], "already-synced")
        self.assertEqual(receipt["origin_sha"], before)
        self.assertEqual(receipt["upstream_sha"], before)
        self.assertIn('"origin_sha": "%s"' % before, result.stdout)

    def test_origin_behind_fast_forwards_to_upstream(self):
        self.fixture.write(self.fixture.upstream_work, {"product.txt": "upstream\n"})
        self.fixture.commit(self.fixture.upstream_work, "upstream change")
        self.fixture.push(self.fixture.upstream_work, self.fixture.upstream_bare)
        upstream = self.fixture.head(self.fixture.upstream_bare)
        result = self.fixture.run()
        self.assert_synced(result)
        self.assertEqual(self.fixture.head(self.fixture.origin_bare), upstream)
        receipt = self.fixture.read_receipt()
        self.assertEqual(receipt["action"], "fast-forward")
        self.assertEqual(receipt["origin_sha"], upstream)

    def test_upstream_ancestor_with_only_allowlisted_overlay_is_accepted(self):
        for path in ALLOWED:
            self.fixture.write(self.fixture.origin_work, {path: "ci\n"})
        self.fixture.commit(self.fixture.origin_work, "fork CI")
        self.fixture.push(self.fixture.origin_work, self.fixture.origin_bare)
        origin = self.fixture.head(self.fixture.origin_bare)
        result = self.fixture.run()
        self.assert_synced(result)
        self.assertEqual(self.fixture.head(self.fixture.origin_bare), origin)
        receipt = self.fixture.read_receipt()
        self.assertEqual(receipt["action"], "already-synced")
        self.assertEqual(sorted(receipt["changed_paths"]), sorted(ALLOWED))

    def test_diverged_merge_keeps_ci_overlay_and_upstream_change(self):
        old_origin = self.fixture.head(self.fixture.origin_bare)
        for path in ALLOWED:
            self.fixture.write(self.fixture.origin_work, {path: "ci\n"})
        self.fixture.commit(self.fixture.origin_work, "fork CI")
        self.fixture.push(self.fixture.origin_work, self.fixture.origin_bare)
        origin_tip = self.fixture.head(self.fixture.origin_bare)
        self.fixture.write(self.fixture.upstream_work, {"README.md": "base\nupstream\n"})
        self.fixture.commit(self.fixture.upstream_work, "upstream change")
        self.fixture.push(self.fixture.upstream_work, self.fixture.upstream_bare)
        upstream = self.fixture.head(self.fixture.upstream_bare)

        result = self.fixture.run()
        self.assert_synced(result)
        candidate = self.fixture.head(self.fixture.origin_bare)
        self.assertNotEqual(candidate, old_origin)
        self.assertNotEqual(candidate, upstream)
        self.assertEqual(self.fixture.parents(self.fixture.origin_bare, candidate),
                         [origin_tip, upstream])
        files = git("ls-tree", "-r", "--name-only", candidate, cwd=self.fixture.origin_bare).stdout
        for path in ALLOWED + ["README.md"]:
            self.assertIn(path, files)
        receipt = self.fixture.read_receipt()
        self.assertEqual(receipt["action"], "merged")
        self.assertEqual(receipt["origin_sha"], candidate)
        self.assertEqual(receipt["upstream_sha"], upstream)
        self.assertEqual(sorted(receipt["changed_paths"]), sorted(ALLOWED))

    def test_product_change_on_origin_is_refused(self):
        self.fixture.write(self.fixture.origin_work, {"product.txt": "not CI\n"})
        self.fixture.commit(self.fixture.origin_work, "product change")
        self.fixture.push(self.fixture.origin_work, self.fixture.origin_bare)
        before = self.fixture.head(self.fixture.origin_bare)
        result = self.fixture.run()
        self.assert_refused(result, "product.txt")
        self.assertEqual(self.fixture.head(self.fixture.origin_bare), before)

    def test_product_change_on_origin_during_merge_is_refused(self):
        self.fixture.write(self.fixture.origin_work, {"product.txt": "not CI\n"})
        self.fixture.commit(self.fixture.origin_work, "product change")
        self.fixture.push(self.fixture.origin_work, self.fixture.origin_bare)
        before = self.fixture.head(self.fixture.origin_bare)
        self.fixture.write(self.fixture.upstream_work, {"README.md": "base\nupstream\n"})
        self.fixture.commit(self.fixture.upstream_work, "upstream change")
        self.fixture.push(self.fixture.upstream_work, self.fixture.upstream_bare)
        result = self.fixture.run()
        self.assert_refused(result, "product.txt")
        self.assertEqual(self.fixture.head(self.fixture.origin_bare), before)

    def test_merge_conflict_is_refused(self):
        self.fixture.write(self.fixture.origin_work, {"README.md": "origin\n"})
        self.fixture.commit(self.fixture.origin_work, "origin edit")
        self.fixture.push(self.fixture.origin_work, self.fixture.origin_bare)
        before = self.fixture.head(self.fixture.origin_bare)
        self.fixture.write(self.fixture.upstream_work, {"README.md": "upstream\n"})
        self.fixture.commit(self.fixture.upstream_work, "upstream edit")
        self.fixture.push(self.fixture.upstream_work, self.fixture.upstream_bare)
        result = self.fixture.run()
        self.assert_refused(result, "conflict")
        self.assertEqual(self.fixture.head(self.fixture.origin_bare), before)

    def test_non_utf8_safe_path_is_reported_exactly(self):
        self.fixture.write(self.fixture.origin_work, {".github/ci/go-race.py": "ci\n"})
        self.fixture.commit(self.fixture.origin_work, "ci")
        weird = "bad\nname.txt"
        with open(os.path.join(self.fixture.origin_work, weird), "w", encoding="utf-8") as handle:
            handle.write("no\n")
        self.fixture.commit(self.fixture.origin_work, "weird path")
        self.fixture.push(self.fixture.origin_work, self.fixture.origin_bare)
        before = self.fixture.head(self.fixture.origin_bare)
        result = self.fixture.run()
        self.assert_refused(result, "bad\\nname.txt")
        self.assertEqual(self.fixture.head(self.fixture.origin_bare), before)

    def test_allowlist_patterns_are_rejected(self):
        with open(self.fixture.allowlist, "w", encoding="utf-8") as handle:
            handle.write(".github/ci/*.py\n")
        result = self.fixture.run()
        self.assert_refused(result, "exact path")


if __name__ == "__main__":
    unittest.main()
