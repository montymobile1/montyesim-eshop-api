#!/usr/bin/env bash
# Copies GitHub qa to GitLab qa and dev, one normal commit per branch. See docs/gitlab-sync.md.
#
#   scripts/sync_to_gitlab.sh [--dry-run] [--yes]
#
# Works on the clone it is in, with its existing remotes "github" and "gitlab" and your own git login.
# Never force-pushes. Only GitLab qa and dev are ever written.
set -euo pipefail

SOURCE=qa
TARGETS=(qa dev)
KEEP=.gitlab-ci.yml  # GitLab's own copy is kept

die() { echo "ERROR: $*" >&2; exit 1; }

usage() {
    cat <<EOF
Usage: scripts/sync_to_gitlab.sh [--dry-run] [--yes]
  --dry-run  show what would change, push nothing
  --yes      push without asking
EOF
}

dry_run=false
yes=false
for arg in "$@"; do
    case $arg in
        --dry-run) dry_run=true ;;
        --yes) yes=true ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown option: $arg" ;;
    esac
done

cd "$(dirname "${BASH_SOURCE[0]}")/.."
for remote in github gitlab; do
    git config --get "remote.$remote.url" >/dev/null || die "add the remote first: git remote add $remote <url>"
done
[[ -z $(git status --porcelain --untracked-files=no) ]] \
    || die "this clone has uncommitted changes. Commit or discard them, then run again."

echo "Fetching GitHub and GitLab"
git fetch --quiet github
git fetch --quiet gitlab

source_sha=$(git rev-parse --verify "refs/remotes/github/$SOURCE^{commit}")
short_sha=$(git rev-parse --short "$source_sha")

# The commits are built in a temporary index: the checked-out branch and files are never touched.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

sync_target() {
    local target=$1 base kept tree commit answer remote_now
    echo
    echo "== GitLab $target <- GitHub $SOURCE @ $short_sha"
    base=$(git rev-parse --verify "refs/remotes/gitlab/$target^{commit}")
    kept=$(git ls-tree "$base" -- "$KEEP" | awk '{print $1 "," $3}')
    [[ -n $kept ]] || die "GitLab $target has no $KEEP to keep. Nothing was pushed to $target."

    GIT_INDEX_FILE=$tmp/$target git read-tree "$source_sha"
    GIT_INDEX_FILE=$tmp/$target git update-index --add --cacheinfo "$kept,$KEEP"
    tree=$(GIT_INDEX_FILE=$tmp/$target git write-tree)

    if [[ $tree == "$(git rev-parse "$base^{tree}")" ]]; then
        echo "already in sync"
        return
    fi

    git --no-pager diff --stat "$base" "$tree"
    if $dry_run; then
        echo "dry run: nothing pushed to GitLab $target"
        return
    fi
    if ! $yes; then
        read -r -p "Push this to GitLab $target? [y/N] " answer || answer=
        if [[ ! $answer =~ ^[Yy]$ ]]; then
            echo "skipped GitLab $target"
            return
        fi
    fi

    commit=$(git commit-tree "$tree" -p "$base" -m "Sync with GitHub $SOURCE @ $short_sha [skip ci]")
    if ! git push gitlab "$commit:refs/heads/$target"; then
        remote_now=$(git ls-remote gitlab "refs/heads/$target" | cut -f1) || remote_now=
        if [[ -n $remote_now && $remote_now != "$base" ]]; then
            die "GitLab $target changed while this was running, so the push was rejected. Nothing was overwritten." \
                "Check the new commits on GitLab $target, then run the script again."
        fi
        die "the push to GitLab $target failed (see the git message above). Nothing was overwritten."
    fi
    echo "synced GitLab $target: $(git rev-parse --short "$commit")"
}

for target in "${TARGETS[@]}"; do
    sync_target "$target"
done
