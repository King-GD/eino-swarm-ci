# eino-swarm-ci

Synchronization-only control repository for the public fork
[King-GD/eino-swarm](https://github.com/King-GD/eino-swarm).

The fork's `main` is upstream
[LubyRuffy/eino-swarm](https://github.com/LubyRuffy/eino-swarm) `main` plus a
small, explicitly allowlisted set of fork-only CI files. This repository owns
the only workflow allowed to push that mirror. Nothing here tests, builds or
runs product code: product repositories are fetched as data and advanced with
git plumbing only.

## Layout

| path | purpose |
|---|---|
| `sync_upstream.py` | The synchronization script. Standard library only. |
| `allowlist.txt` | Exact, repository-relative paths that may differ from upstream. |
| `.github/workflows/sync-upstream.yml` | Scheduled/manual workflow; job `sync-main` and the public receipt job. |
| `tests/test_sync_upstream.py` | Isolated local tests over bare repositories; no network or credentials. |
| `README.md` | This document. |

## What a run does

1. Fetches `refs/heads/main` from the public origin and upstream HTTPS URLs into
   a fresh bare scratch repository and pins both commit SHAs for the whole run.
2. Decides the action from ancestry:
   - equal, or upstream is an ancestor of origin -> `already-synced`; the
     candidate is origin `main` and nothing is pushed;
   - origin is an ancestor of upstream -> `fast-forward`; the candidate is the
     upstream commit;
   - otherwise -> `merged`: `git merge-tree --write-tree <origin> <upstream>`
     builds the tree and `git commit-tree` writes a merge commit whose parents
     are exactly `[origin, upstream]`. A conflict refuses the run.
3. Compares the final candidate tree with the pinned upstream tree using
   `git diff --no-renames --name-only -z`. Every changed path must appear
   verbatim in `allowlist.txt`; anything else refuses the run. This check also
   runs when upstream is already an ancestor, so ordinary product commits on
   the fork are refused instead of silently accepted.
4. Pushes the candidate with a normal `git push` (`--porcelain`, never forced)
   only when the candidate differs from origin. The candidate always has origin
   as its first parent, so the push is a fast-forward.
5. Re-reads origin `main` from the push URL and from the fetch URL when they
   differ, and re-reads upstream `main`. A moved upstream, a rejected push or a
   mismatched origin refuses the run and publishes no receipt.
6. Prints and writes a JSON receipt:

   ```json
   {"verified": true, "origin_sha": "<40 hex>", "upstream_sha": "<40 hex>",
    "action": "already-synced|fast-forward|merged", "origin_before": "<40 hex>",
    "changed_paths": ["..."]}
   ```

The receipt is only written after the pushed and upstream references have been
re-read. The `sync-receipt <origin SHA> <upstream SHA>` job name is the public,
machine-readable receipt consumed by the product CI gate through the Actions
jobs REST API; it is created only when `sync-main` succeeded.

## Allowlist

`allowlist.txt` is exact: one repository-relative path per line, `#` comments
and blank lines ignored, no globs, no absolute paths, no `..`. The current
fork-only CI paths are:

```
.github/ci/go-race.py
.github/workflows/pr-verify.md
.github/workflows/pr-verify.yml
```

Adding, renaming or removing a fork-only CI path is a coordinated change: update
the product PR and this file in the same change. Do not allowlist product files;
a fork-only edit to an upstream-owned file (including `CHANGELOG.md` or
`docs/TESTING.md`) would diverge forever and eventually conflict with upstream.
Fork-only CI is documented in `.github/workflows/pr-verify.md` in the product
repository for that reason.

## Schedule and concurrency

- Cron `5,20,35,50 * * * *`: every fifteen minutes, offset from the hour.
- `workflow_dispatch` runs the same job manually.
- `concurrency: sync-upstream` with `cancel-in-progress: false` serializes runs.
  A queued run waits for the active one; a push is never abandoned between the
  ref update and verification.

## Deployment prerequisites (owner)

1. Create the public `King-GD/eino-swarm-ci` repository with `main` as the
   default branch. Push these files to it.
2. Create a repository-scoped SSH deploy key with **write** access on
   `King-GD/eino-swarm`. Store its private key as the Actions secret
   `ORIGIN_SYNC_KEY` in this repository. The key is never used for fetching.
3. Enable Actions. The workflow needs no other secret and no repository
   permission beyond the default read-only token.
4. Run the workflow once manually and confirm the `sync-main` job and the
   `sync-receipt <origin> <upstream>` job are green. The first run may
   fast-forward the fork to upstream or merge a fork overlay.

The workflow installs GitHub.com's published SSH host keys from
[`.github/github_known_hosts`](.github/github_known_hosts). SSH uses this file
with `StrictHostKeyChecking=yes`. When GitHub rotates a host key, update the
corresponding entry and compare the output of
`ssh-keygen -E sha256 -lf .github/github_known_hosts` with the
[official SSH key fingerprints](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)
before merging. The private key is written with umask `0077`, referenced only
by path through `GIT_SSH_COMMAND`, and removed in an `always()` step.

## Security model

- No product checkout exists. The scratch repository is created with
  `git init --bare`; merges use `merge-tree` and `commit-tree` plumbing.
- `GIT_CONFIG_NOSYSTEM=1` and `GIT_CONFIG_GLOBAL=/dev/null` are set for every
  git call, so no system or user configuration, filter, merge driver or
  fsmonitor can be loaded. Product `.gitattributes` names cannot execute
  anything without a configured driver.
- Hooks in the scratch repository are samples only, and plumbing commands do
  not run them.
- Fetch uses public HTTPS URLs. The deploy key is used only for the push, after
  which origin and upstream are re-read.
- No regex or path glob is applied to repository content; the allowlist is a
  set of exact byte paths produced by `git diff -z`.

## Failure behavior

A refused run exits nonzero, prints `sync-upstream: refused: <reason>` and
writes no receipt. Reasons include: a merge conflict, a changed path outside
the allowlist, a rejected (non-fast-forward) push, origin not matching the
candidate after the push, or upstream moving during the run. When no push
happened, origin is untouched. When a push succeeded but the post-push check
failed, the next scheduled run re-verifies against fresh references; the
product gate stays red until a verified receipt exists.

## Local testing

The tests build isolated bare repositories under a temporary directory and
invoke the real script. They need only `git` (2.38 or newer for
`merge-tree --write-tree`) and Python 3:

```bash
python3 -m unittest discover -s tests -v
```

Covered cases: equal trees, origin behind (fast-forward), upstream already an
ancestor with an allowlisted overlay, diverged history with a CI overlay,
disallowed product changes (ancestor and merge cases), merge conflict, exact
reporting of a path containing a newline, and rejection of a pattern in the
allowlist.
