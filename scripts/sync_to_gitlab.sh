#!/usr/bin/env bash
# Copies GitHub qa to GitLab qa and dev, one normal commit per branch. See docs/gitlab-sync.md.
#
#   scripts/sync_to_gitlab.sh [--dry-run] [--yes]
#
# Uses your own git login for both remotes. Never force-pushes. Only GitLab qa and dev are ever written.
set -euo pipefail

GITHUB_URL=https://github.com/montymobile1/montyesim-eshop-api.git
GITLAB_URL=https://gitlab.com/monty-mobile1/esim/B2C-Reseller-OSS/esim-reseller-backend-oss.git
CLONE_DIR=${SYNC_CLONE_DIR:-$HOME/projects/e-sim/branch-sync/montyesim-eshop-api}
SOURCE=qa
TARGETS=(qa dev)
KEEP=.gitlab-ci.yml  # GitLab's own copy is kept

die() { echo "ERROR: $*" >&2; exit 1; }

usage() {
    cat <<EOF
Usage: scripts/sync_to_gitlab.sh [--dry-run] [--yes]
  --dry-run  show what would change, push nothing
  --yes      push without asking
  SYNC_CLONE_DIR  the dedicated clone (now: $CLONE_DIR)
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

ensure_remote() {
    local name=$1 url=$2
    if ! git config --get "remote.$name.url" >/dev/null; then
        git remote add "$name" "$url"
    elif [[ $(git config --get "remote.$name.url") != "$url" ]]; then
        git remote set-url "$name" "$url"
    fi
}

if [[ ! -e $CLONE_DIR ]]; then
    echo "Creating the dedicated clone in $CLONE_DIR"
    git clone --quiet --origin github "$GITHUB_URL" "$CLONE_DIR"
fi
cd "$CLONE_DIR"
[[ $(git rev-parse --show-toplevel 2>/dev/null) == "$(pwd -P)" ]] || die "$CLONE_DIR is not the root of a git clone"
[[ -z $(git status --porcelain --untracked-files=no) ]] \
    || die "$CLONE_DIR has uncommitted changes. Commit or discard them, then run again."

ensure_remote github "$GITHUB_URL"
ensure_remote gitlab "$GITLAB_URL"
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
