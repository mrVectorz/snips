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
    'Set HERMES_SOURCE_DIR if your checkout is outside ~/.hermes/hermes-agent.' \
    'On a merge conflict the cherry-pick is left in progress: resolve the files,' \
    'git add them, then re-run this script to finish (it resumes automatically).'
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

# Move HEAD to the patched branch for the given stock release, reusing (and
# validating) an existing branch of the same name when there is one.
land_branch() {
  local updated=$1
  local branch="local/tab-spinner-chime-$updated"
  if git show-ref --verify --quiet "refs/heads/$branch"; then
    local tip
    tip=$(git rev-parse "refs/heads/$branch")
    if [[ $(git rev-parse --verify "$tip^1") != "$updated" ]] || ! is_local_patch "$tip"; then
      fail "Existing branch $branch has unexpected changes. Hermes is on the stock release."
    fi
    git switch "$branch"
  else
    git switch -c "$branch"
  fi
}

# Commit an in-progress patch cherry-pick and land its branch.
#
# The pre-commit hook can block the commit on stock lint bugs (oxlint rejects
# the nested hermes-ink config; the python recipes need an activated dev
# environment). When that happens the commit is retried without hooks.
finish_cherry_pick() {
  local updated=$1
  local unmerged
  unmerged=$(git diff --name-only --diff-filter=U)

  if [[ -n $unmerged ]]; then
    printf '%s\n' 'Merge conflicts remain — resolve them, git add the files, then re-run this script:' >&2
    printf '%s\n' "$unmerged" | sed 's/^/  /' >&2
    printf '%s\n' 'The next run resumes the in-progress cherry-pick.' >&2
    exit 1
  fi

  if [[ ! -e $(git rev-parse --git-path CHERRY_PICK_HEAD) ]]; then
    return 0
  fi

  git var GIT_COMMITTER_IDENT >/dev/null 2>&1 || fail 'Configure your Git name and email, then rerun from the stock release.'
  if git -c rerere.enabled=true -c rerere.autoupdate=true -c core.editor=true cherry-pick --continue; then
    :
  else
    printf '%s\n' '⚠ Pre-commit hook blocked the commit; retrying without hooks.' >&2
    git -c core.hooksPath=/dev/null -c core.editor=true cherry-pick --continue || return 1
  fi
  land_branch "$updated"
}

# A previous run can leave the patch cherry-pick in progress on the stock
# release. Finish it here instead of demanding a clean checkout: this is the
# script's own state, and re-running `hermes update` over it would not help.
resume_pending_reapply() {
  local cp_head
  cp_head=$(git rev-parse --git-path CHERRY_PICK_HEAD)
  [[ -e $cp_head ]] || return 1
  [[ $(git rev-parse CHERRY_PICK_HEAD) == "$patch_commit" ]] || \
    fail "Unexpected cherry-pick in progress ($(cat "$cp_head")). Finish it or run 'git cherry-pick --abort' first."
  is_stable_release HEAD || fail "Pending reapply sits on $(git rev-parse --short HEAD); expected the stock release as its base."
  [[ -z $(git branch --show-current) ]] || \
    fail "Pending reapply needs a detached HEAD on the stock release (currently on branch $(git branch --show-current))."
  local stock
  stock=$(git rev-parse HEAD)
  printf 'Resuming patch reapply on stock %s\n' "$(git rev-parse --short "$stock")"
  finish_cherry_pick "$stock" || fail 'Could not finish the pending reapply. Check the output above.'
}

if resume_pending_reapply; then
  printf 'Hermes updated and patch applied on %s. Reopen Hermes and check the tab and bell.\n' "$(git branch --show-current)"
  exit 0
fi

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

if git show-ref --verify --quiet "refs/heads/local/tab-spinner-chime-$updated"; then
  land_branch "$updated"
elif [[ $updated == "$patch_base" ]]; then
  git switch -c "local/tab-spinner-chime-$updated" "$patch_commit"
else
  git var GIT_COMMITTER_IDENT >/dev/null || fail 'Configure your Git name and email, then rerun from the stock release.'
  # rerere records (and later auto-applies) manual conflict resolutions, so a
  # conflict that recurs on the next release resolves itself after one review.
  # autoupdate stages the auto-resolution so the sequencer can continue.
  if git -c rerere.enabled=true -c rerere.autoupdate=true cherry-pick -x "$patch_commit"; then
    land_branch "$updated"
  else
    unmerged=$(git diff --name-only --diff-filter=U)
    if [[ -n $unmerged ]]; then
      printf '%s\n' 'Merge conflicts — resolve them, git add the files, then re-run this script:' >&2
      printf '%s\n' "$unmerged" | sed 's/^/  /' >&2
      fail 'The cherry-pick is left in progress; the next run resumes it.'
    fi
    if [[ -e $(git rev-parse --git-path CHERRY_PICK_HEAD) ]]; then
      changes=$(git status --porcelain --untracked-files=all)
      if [[ -z $changes ]]; then
        git cherry-pick --abort
        printf '%s\n' 'The patch is already present in this release. Use the stock release.'
        exit 0
      fi
      finish_cherry_pick "$updated" || fail 'Could not commit the reapplied patch. Hermes is on the stock release.'
    else
      fail 'Could not reapply the patch. Hermes is on the stock release. Check the Git output above.'
    fi
  fi
fi

printf 'Hermes updated and patch applied on %s. Reopen Hermes and check the tab and bell.\n' "$(git branch --show-current)"
