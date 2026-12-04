#!/usr/bin/env python3
"""Synchronize the fork's main with upstream main, with an exact path allowlist.

The fork (King-GD/eino-swarm) carries upstream history plus a few fork-only CI
files. This script:

1. fetches origin main and upstream main once and pins both commits;
2. decides whether origin is already synced (equal, or upstream is an ancestor),
   can fast-forward (origin is an ancestor of upstream), or needs a merge;
3. for a merge, uses ``git merge-tree``/``git commit-tree`` plumbing so no
   product working tree is ever checked out and no product code can run;
4. compares the final candidate tree against the pinned upstream tree by exact
   NUL-separated paths, refusing any path outside the allowlist;
5. pushes the candidate with a normal (never forced) push, then re-reads the
   origin and upstream references before declaring success;
6. writes and prints a machine-readable verified receipt.

Only ``git`` plumbing runs against product data. The script uses a fresh bare
repository while system and global git configuration are disabled, so attributes
or filters from the fetched trees cannot execute anything.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

BRANCH = "main"
MAIN_REF = "refs/heads/" + BRANCH
ORIGIN_REF = "refs/remotes/origin/" + BRANCH
UPSTREAM_REF = "refs/remotes/upstream/" + BRANCH
SHA = re.compile(r"^[0-9a-f]{40}$")
COMMIT_NAME = "eino-swarm-ci"
# A fixed, non-personal identity for the merge commits this job pushes.
COMMIT_EMAIL = "eino-swarm-ci@" + "users.noreply.github.com"


class Refusal(Exception):
    """A deliberate refusal; the caller prints the reason and exits nonzero."""


def log(message):
    print("sync-upstream: " + message, flush=True)


def git_env():
    """Return an environment that cannot load user/system config or prompt."""
    env = dict(os.environ)
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/bin/false",
            "GIT_PAGER": "cat",
            "LC_ALL": "C",
        }
    )
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        env.pop(name, None)
    return env


def git(repo, args, check=True, text=True):
    proc = subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        text=text,
        env=git_env(),
    )
    if check and proc.returncode != 0:
        detail = proc.stderr if text else proc.stderr.decode("utf-8", "replace")
        raise Refusal("git %s failed: %s" % (" ".join(args), detail.strip()[-2000:]))
    return proc


def checked_sha(value, what):
    value = value.strip()
    if not SHA.fullmatch(value):
        raise Refusal("%s did not resolve to a commit SHA: %r" % (what, value))
    return value


def parse_allowlist(path):
    """Read exact repo-relative paths; the format is one path per line."""
    allowed = []
    with open(path, "rb") as handle:
        for number, raw in enumerate(handle.read().splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith(b"#"):
                continue
            if line.startswith(b"./") or line.startswith(b"/") or b".." in line.split(b"/"):
                raise Refusal("allowlist line %d is not a repo-relative path: %r" % (number, line))
            if any(ch in line for ch in b"*?["):
                raise Refusal("allowlist line %d must be an exact path, not a pattern: %r" % (number, line))
            allowed.append(line)
    if not allowed:
        raise Refusal("allowlist %s is empty" % path)
    return allowed


def show(path):
    """Render a raw git path for logs without losing bytes."""
    return path.decode("utf-8", "backslashreplace")


def prepare_workdir(path):
    if path:
        os.makedirs(path, exist_ok=True)
        if os.listdir(path):
            raise Refusal("workdir %s is not empty; refusing to reuse it" % path)
    else:
        path = tempfile.mkdtemp(prefix="sync-upstream-")
    git(path, ["init", "--quiet", "--bare", "."])
    return path


def fetch(repo, url, refspec):
    git(repo, ["fetch", "--quiet", "--no-tags", url, refspec])


def rev(repo, ref):
    return checked_sha(git(repo, ["rev-parse", "--verify", ref]).stdout, ref)


def is_ancestor(repo, older, newer):
    proc = git(repo, ["merge-base", "--is-ancestor", older, newer], check=False)
    if proc.returncode not in (0, 1):
        raise Refusal(
            "merge-base --is-ancestor %s %s failed: %s" % (older, newer, proc.stderr.strip())
        )
    return proc.returncode == 0


def merge_candidate(repo, origin, upstream):
    proc = git(repo, ["merge-tree", "--write-tree", "--name-only", origin, upstream], check=False)
    if proc.returncode != 0:
        detail = "\n".join(
            line for line in proc.stdout.splitlines()[1:] if line.strip()
        ).strip()
        raise Refusal(
            "upstream merge conflicts with origin main" + (": " + detail if detail else "")
        )
    tree = proc.stdout.splitlines()[0].strip() if proc.stdout.strip() else ""
    if not SHA.fullmatch(tree):
        raise Refusal("merge-tree did not report a tree object: %r" % proc.stdout[:200])
    message = "Merge upstream main (%s) into %s" % (upstream, BRANCH)
    created = git(
        repo,
        [
            "-c", "user.name=" + COMMIT_NAME,
            "-c", "user.email=" + COMMIT_EMAIL,
            "commit-tree", tree, "-p", origin, "-p", upstream, "-m", message,
        ],
    ).stdout
    candidate = checked_sha(created, "merge commit")
    if rev(repo, candidate) != candidate:
        raise Refusal("merge commit %s is not readable" % candidate)
    parents = git(repo, ["cat-file", "-p", candidate]).stdout.splitlines()
    expected = ["parent " + origin, "parent " + upstream]
    found = [line for line in parents if line.startswith("parent ")]
    if found[:2] != expected or len(found) != 2:
        raise Refusal("merge commit parents are %r, expected %r" % (found, expected))
    return candidate


def changed_paths(repo, upstream, candidate):
    proc = git(
        repo,
        ["diff", "--no-renames", "--no-ext-diff", "--name-only", "-z", upstream, candidate],
        text=False,
    )
    return [path for path in proc.stdout.split(b"\0") if path]


def ls_remote(repo, url, ref=MAIN_REF):
    proc = git(repo, ["ls-remote", "--", url, ref], check=False)
    if proc.returncode != 0:
        raise Refusal("cannot read %s %s: %s" % (url, ref, proc.stderr.strip()[-1000:]))
    rows = [line.split("\t") for line in proc.stdout.splitlines() if line.strip()]
    if len(rows) != 1 or len(rows[0]) != 2 or rows[0][1] != ref:
        raise Refusal("%s did not report exactly %s (saw %r)" % (url, ref, proc.stdout.strip()))
    return checked_sha(rows[0][0], "%s %s" % (url, ref))


def push(repo, url, candidate):
    proc = git(
        repo,
        ["push", "--porcelain", "--", url, "%s:%s" % (candidate, MAIN_REF)],
        check=False,
    )
    if proc.returncode != 0:
        raise Refusal(
            "normal push to %s was rejected: %s"
            % (url, (proc.stderr.strip() or proc.stdout.strip())[-2000:])
        )
    log("push result=accepted url=%s" % url)


def sync(args):
    allowed = parse_allowlist(args.allowlist)
    receipt_path = args.receipt
    if receipt_path and os.path.exists(receipt_path):
        os.unlink(receipt_path)
    workdir = prepare_workdir(args.workdir)
    temporary = not args.workdir
    try:
        fetch(workdir, args.origin_url, "+%s:%s" % (MAIN_REF, ORIGIN_REF))
        fetch(workdir, args.upstream_url, "+%s:%s" % (MAIN_REF, UPSTREAM_REF))
        origin = rev(workdir, ORIGIN_REF)
        upstream = rev(workdir, UPSTREAM_REF)
        log("pinned origin=%s upstream=%s" % (origin, upstream))
        log("allowlist=%d paths" % len(allowed))

        if origin == upstream:
            candidate, action = origin, "already-synced"
            log("decision=already-synced reason=origin and upstream are the same commit")
        elif is_ancestor(workdir, upstream, origin):
            candidate, action = origin, "already-synced"
            log("decision=already-synced reason=upstream %s is an ancestor of origin" % upstream)
        elif is_ancestor(workdir, origin, upstream):
            candidate, action = upstream, "fast-forward"
            log("decision=fast-forward reason=origin %s is an ancestor of upstream" % origin)
        else:
            candidate = merge_candidate(workdir, origin, upstream)
            action = "merged"
            log("decision=merged candidate=%s parents=%s,%s" % (candidate, origin, upstream))

        changed = changed_paths(workdir, upstream, candidate)
        outside = [path for path in changed if path not in allowed]
        if outside:
            raise Refusal(
                "candidate changes paths outside the allowlist: %s"
                % json.dumps([show(path) for path in sorted(outside)], ensure_ascii=False)
            )
        missing = [path for path in allowed if path not in changed]
        log(
            "candidate=%s changed=%d allowlisted=%d unchanged_allowed=%d"
            % (candidate, len(changed), len(changed) - len(missing), len(missing))
        )
        for path in changed:
            log("changed path=%s" % show(path))

        if candidate != origin:
            push(workdir, args.push_url, candidate)
        else:
            log("push result=skipped reason=origin main already contains the candidate")

        pushed = ls_remote(workdir, args.push_url)
        if pushed != candidate:
            raise Refusal(
                "pushed origin main is %s, expected %s" % (pushed, candidate)
            )
        if args.origin_url != args.push_url:
            fetched_origin = ls_remote(workdir, args.origin_url)
            if fetched_origin != candidate:
                raise Refusal(
                    "origin fetch URL reports %s, expected %s" % (fetched_origin, candidate)
                )
        fresh_upstream = ls_remote(workdir, args.upstream_url)
        if fresh_upstream != upstream:
            raise Refusal(
                "upstream moved during the sync: pinned %s, now %s; refusing a stale receipt"
                % (upstream, fresh_upstream)
            )
        log("verified origin=%s upstream=%s action=%s" % (candidate, upstream, action))

        receipt = {
            "verified": True,
            "origin_sha": candidate,
            "upstream_sha": upstream,
            "action": action,
            "origin_before": origin,
            "changed_paths": [show(path) for path in changed],
        }
        encoded = json.dumps(receipt, sort_keys=True)
        log("receipt " + encoded)
        if receipt_path:
            with open(receipt_path, "w", encoding="utf-8") as handle:
                handle.write(encoded + "\n")
        return receipt
    finally:
        if temporary:
            shutil.rmtree(workdir, ignore_errors=True)


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin-url", required=True, help="public URL of the fork repository")
    parser.add_argument("--push-url", help="push URL of the fork; defaults to --origin-url")
    parser.add_argument("--upstream-url", required=True, help="public URL of upstream")
    parser.add_argument("--allowlist", required=True, help="exact fork-only path allowlist")
    parser.add_argument("--workdir", help="empty scratch directory; a temporary one by default")
    parser.add_argument("--receipt", help="write the verified receipt JSON here")
    args = parser.parse_args(argv)
    if not args.push_url:
        args.push_url = args.origin_url
    try:
        sync(args)
    except Refusal as error:
        print("sync-upstream: refused: %s" % error, file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
