#!/usr/bin/env bash
set -euo pipefail

patch_commit=8cf714aca84bec87546dc30e95bde7e22191e63c
patch_base=a6d60eda2aa6d0bf59189a79647ca8e35600a141
patch_repo=https://github.com/mrVectorz/hermes-agent.git
patch_ref=refs/heads/feat/tab-spinner-chime
source_dir=${HERMES_SOURCE_DIR:-"$HOME/.hermes/hermes-agent"}

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

if [[ ${1:-} == --help || ${1:-} == -h ]]; then
  printf '%s\n' 'Usage: update-with-tab-chime.sh' \
    'Update the Hermes stable source install, then reapply the terminal tab patch.' \
    'Set HERMES_SOURCE_DIR if your checkout is outside ~/.hermes/hermes-agent.'
  exit 0
fi
[[ $# == 0 ]] || fail 'Run update-with-tab-chime.sh --help for usage.'

cd -- "$source_dir" || fail "Cannot open Hermes checkout: $source_dir"
[[ -e .git && -x .hermes/bin/hermes ]] || fail 'Expected a Git source install with a local Hermes launcher.'
origin=$(git remote get-url origin | tr '[:upper:]' '[:lower:]')
case ${origin%.git} in
  https://github.com/nousresearch/hermes-agent|git@github.com:nousresearch/hermes-agent|\
  ssh://git@github.com/nousresearch/hermes-agent) ;;
  *) fail 'Expected origin to point at the upstream NousResearch/hermes-agent repository.' ;;
esac

lock=$(git rev-parse --git-path tab-chime-update.lock)
mkdir -- "$lock" || fail "Could not acquire $lock. Check for another tab chime update."
trap 'rmdir -- "$lock"' EXIT

require_clean_checkout() {
  local state changes
  for state in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-apply rebase-merge sequencer hermes-update-pull; do
    [[ ! -e $(git rev-parse --git-path "$state") ]] || fail "Resolve the in-progress operation ($state) before continuing."
  done
  changes=$(git status --porcelain --untracked-files=all)
  [[ -z $changes ]] || fail 'Hermes checkout has changes. Review git status before continuing.'
}

is_stable_release() {
  local tags
  tags=$(git tag --points-at "$1") || return 1
  grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+$' <<< "$tags"
}

is_local_patch() {
  local message
  [[ $1 != "$patch_commit" ]] || return 0
  message=$(git show -s --format=%B "$1") || return 1
  grep -Fxq "(cherry picked from commit $patch_commit)" <<< "$message"
}

require_clean_checkout
start=$(git rev-parse HEAD)
start_branch=$(git branch --show-current)
stock=$start
if ! is_stable_release "$start"; then
  is_local_patch "$start" || fail 'Start from the pinned patch, a patch applied by this wrapper, or a tagged stable release.'
  if [[ $start == "$patch_commit" ]]; then
    # A shallow fork checkout can mark the patch commit as a root.
    stock=$patch_base
  else
    stock=$(git rev-parse "$start^1")
  fi
  if [[ -z $start_branch ]]; then
    start_branch="local/tab-spinner-chime-$stock"
    if git show-ref --verify --quiet "refs/heads/$start_branch"; then
      [[ $(git rev-parse "refs/heads/$start_branch") == "$start" ]] || fail "Existing branch $start_branch points at a different commit."
    else
      git branch "$start_branch" "$start"
    fi
  fi
fi

if ! git cat-file -e "$patch_commit^{commit}"; then
  git fetch --no-tags "$patch_repo" "$patch_ref"
  git cat-file -e "$patch_commit^{commit}" || fail 'The fork no longer carries the pinned patch.'
fi
git cat-file -e "$stock^{commit}" || fail 'The stock base is missing from this checkout.'

if [[ $start != "$stock" || -n $start_branch ]]; then
  git switch --detach "$stock"
fi
printf 'Updating Hermes from stock commit %s\n' "$stock"
if ./.hermes/bin/hermes update --channel stable; then
  require_clean_checkout
else
  status=$?
  printf '%s\n' 'Hermes update failed. Check its output before retrying.' \
    'Any previous patched branch is still available.' >&2
  exit "$status"
fi

updated=$(git rev-parse HEAD)
if [[ -n $(git branch --show-current) ]]; then
  git switch --detach "$updated"
fi
if git merge-base --is-ancestor "$patch_commit" "$updated"; then
  printf '%s\n' 'This release already contains the pinned patch. Use the stock release.'
  exit 0
fi
if [[ $start != "$stock" && $updated == "$stock" ]]; then
  git switch "$start_branch"
  printf '%s\n' 'Hermes stayed on the same stable release. Restored the patched branch.'
  exit 0
fi

branch="local/tab-spinner-chime-$updated"
if git show-ref --verify --quiet "refs/heads/$branch"; then
  tip=$(git rev-parse "refs/heads/$branch")
  if [[ $(git rev-parse --verify "$tip^1") != "$updated" ]] || ! is_local_patch "$tip"; then
    fail "Existing branch $branch has unexpected changes. Hermes is on the stock release."
  fi
  git switch "$branch"
elif [[ $updated == "$patch_base" ]]; then
  git switch -c "$branch" "$patch_commit"
else
  git var GIT_COMMITTER_IDENT >/dev/null || fail 'Configure your Git name and email, then rerun from the stock release.'
  if git -c rerere.enabled=false cherry-pick -x "$patch_commit"; then
    git switch -c "$branch"
  else
    if [[ -e $(git rev-parse --git-path CHERRY_PICK_HEAD) ]]; then
      changes=$(git status --porcelain --untracked-files=all)
      git cherry-pick --abort
      if [[ -z $changes ]]; then
        printf '%s\n' 'The patch is already present in this release. Use the stock release.'
        exit 0
      fi
    fi
    fail 'Could not reapply the patch. Hermes is on the stock release. Check the Git output above.'
  fi
fi

printf 'Hermes updated and patch applied on %s. Reopen Hermes and check the tab and bell.\n' "$branch"
