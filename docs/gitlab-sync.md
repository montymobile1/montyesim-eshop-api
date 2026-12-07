# GitHub to GitLab sync

GitHub is where this project is developed. The `qa` and `dev` branches on GitLab are copies of GitHub `qa`, updated by
`scripts/sync_to_gitlab.sh`.

**Rule: changes go to GitHub only.** A change made directly on GitLab `qa` or `dev` is removed from the files by the next
sync (it stays in the GitLab history). The one exception is `.gitlab-ci.yml`, which is edited on GitLab.

## Setup, once

Use a separate clone only for syncing, with two remotes named `github` and `gitlab`:

```bash
git clone --origin github <github url> gitlab-sync
cd gitlab-sync
git switch qa
git remote add gitlab <gitlab url>
```

You need bash, git, and a git login that can read GitHub and push to GitLab `qa` and `dev`. The script uses your existing
login; it does not read, print or store credentials itself.

## When to run it

After every merge into GitHub `qa`. Nothing runs it automatically. From the sync clone:

```bash
scripts/sync_to_gitlab.sh --dry-run   # show what would change, push nothing
scripts/sync_to_gitlab.sh             # show the changes and ask before each push
scripts/sync_to_gitlab.sh --yes       # push without asking
```

## What it does

1. Stops if the `github` or `gitlab` remote is missing, or if the clone has uncommitted changes to tracked files. Untracked
   files are ignored: they are never part of a sync.
2. Fetches both remotes. `--dry-run` does this too.
3. For GitLab `qa`, then `dev`: builds one commit on top of the GitLab branch with exactly the files of GitHub `qa`, except
   `.gitlab-ci.yml`, which stays as it is on that GitLab branch.
4. Prints `already in sync` if there is nothing to change. Otherwise it shows the diff, asks, and pushes normally.

The commit is named `Sync with GitHub qa @ <sha> [skip ci]`, so GitLab does not start a pipeline for it.

It never force-pushes, and it never writes to any other GitLab branch or to GitHub.

## If the push is rejected

If someone pushed to the GitLab branch while the script was running, it stops and overwrites nothing. Look at the new
commits, move anything worth keeping to GitHub, and run the script again. If `qa` was already pushed, the next run reports it
as in sync and continues with `dev`.

## Undo a sync

Revert the sync commit on GitLab. For `qa` (use `dev` in the same way), from the sync clone:

```bash
git fetch gitlab
git log --oneline -5 gitlab/qa            # find the sync commit
git switch -c undo-sync-qa --no-track gitlab/qa
git revert <sync commit>
git push gitlab HEAD:qa                   # a normal push, no force
git switch qa
```

The next sync copies GitHub `qa` again and brings the change back. If the change itself is wrong, revert it on GitHub too.
