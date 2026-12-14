# Hermes terminal status and completion chime

I leave Hermes running in a terminal tab while I work in another one. I added a spinner to the tab title so I can see when a turn is still running. I also enabled the terminal bell so I can hear when a foreground turn finishes successfully. Here's how I set it up on another machine while the change is under upstream review.

## 1. Check the install

Use Bash and a working Hermes source install on Linux, macOS or WSL2. This procedure uses the default checkout path. If you installed Hermes somewhere else, use the checkout that your `hermes` launcher runs. If you're starting from scratch, install Hermes and confirm you can get a reply before applying the change. [Hermes installation guide](https://hermes-agent.nousresearch.com/docs/getting-started/installation)

Close the Hermes terminal sessions that use this checkout. Run the following from your shell and record the branch name, if any, for rollback.

```bash
command -v hermes
hermes --version
cd "$HOME/.hermes/hermes-agent"
git status --short --branch
git rev-parse HEAD
```

Start with a clean checkout at `a6d60eda2aa6d0bf59189a79647ca8e35600a141`. That's the commit tagged `v0.23.6` and the base of my change. If the machine is on a different revision, keep its current checkout and use a separate v0.23.6 source install for this procedure. [Hermes v0.23.6 release](https://github.com/NousResearch/hermes-agent/releases/tag/v0.23.6)

## 2. Apply the change

Fetch the branch from my fork and check out the pinned commit on a local branch. The checks stop this block if the checkout has pending changes, the base is different, or the fork no longer carries the pinned commit. [Patch commit](https://github.com/mrVectorz/hermes-agent/commit/8cf714aca84bec87546dc30e95bde7e22191e63c)

```bash
patch_commit=8cf714aca84bec87546dc30e95bde7e22191e63c

test -z "$(git status --porcelain)" &&
  test "$(git rev-parse HEAD)" = a6d60eda2aa6d0bf59189a79647ca8e35600a141 &&
  git fetch --no-tags https://github.com/mrVectorz/hermes-agent.git refs/heads/feat/tab-spinner-chime &&
  git merge-base --is-ancestor "$patch_commit" FETCH_HEAD &&
  git switch -c local/tab-spinner-chime "$patch_commit" &&
  git show -s --format='%H %s' HEAD
```

**Pass** -- The last command shows the pinned hash and `feat(cli,tui): animate terminal tabs during foreground turns`. If the local branch already exists from an earlier run, verify its commit before switching to it.

## 3. Turn on the chime and verify

Run the config commands against the same profile you use for chat. If you select a named profile, use `hermes --profile NAME` for the config and launch commands below. Record the previous completion-bell setting.

```bash
hermes config show | sed -n '/Bell:/p'
hermes config set display.bell_on_complete true
hermes config show | sed -n '/Bell:/p'
```

The second config read should show `complete=on`. The chime comes from your terminal's audible bell. In the same terminal, run `printf '\a'` to check that you can hear it. If it's silent, enable the audible bell in your terminal settings and try again. If you're using tmux or another multiplexer, do the first check in a plain terminal tab so you can tell which layer is handling the bell and title.

Some terminals ignore the TTY bell even when their audible-bell setting is on. Ptyxis 50.1 on Fedora 44 is a confirmed case: `audible-bell` and `visual-bell` are both enabled, yet a bell produces no sound and no flash, while ptyxis's own UI sounds play fine. The patch therefore includes a desktop-side fallback: `display.bell_desktop_chime` plays the freedesktop `bell.oga` through `paplay` (falling back to `canberra-gtk-play`) alongside the TTY bell, on turn completion or blocking prompts. Enable it in the affected profile:

```bash
hermes config set display.bell_desktop_chime true
```

On a terminal whose TTY bell already works, both sounds play, so leave the flag off there.

Start the client you use. For the TUI, force a rebuild on the first launch so the bundle includes the patch. Hermes uses its managed Node.js and pnpm for the build.

```bash
hermes --cli
```

```bash
(unset HERMES_TUI_DIR; HERMES_TUI_FORCE_BUILD=1 hermes --tui)
```

1. At the prompt, look for `✓` in the tab title.
2. Submit a prompt that takes a few seconds. I use “Run `sleep 5`, then reply with ‘done’.” If the TUI stops for an approval, expect `⚠` until you answer it. While the turn runs, the tab should animate.
3. Let the turn finish. The tab should return to `✓` and you should hear a chime — the terminal bell, or the desktop chime when `bell_desktop_chime` is on. Run a second turn and interrupt it with Ctrl+C while it's working. The title should return to idle without a completion bell once the interruption settles.
4. Exit Hermes. The previous title should come back on terminals that support saving it.

If the title stays fixed, check that you're in an interactive terminal with a `TERM` other than `dumb` and that the tab displays application titles. If the TUI starts with an older bundle, check the rebuild output and confirm the launcher points at the patched checkout.

## 4. Update Hermes and reapply the patch

For routine updates I run [update-with-tab-chime.sh](update-with-tab-chime.sh) from a regular shell after closing my Hermes terminal sessions. It works with the pinned patch, a patched branch created by the wrapper, or a tagged stable source checkout. Keep `origin` pointed at NousResearch and have your Git name and email set so Git can record the patch on a newer release.

```bash
~/Documents/snips/hermes/update-with-tab-chime.sh
```

If your Hermes checkout is elsewhere, pass its path with `HERMES_SOURCE_DIR`.

```bash
HERMES_SOURCE_DIR="$HOME/src/hermes-agent" ~/Documents/snips/hermes/update-with-tab-chime.sh
```

The wrapper checks for a clean checkout, switches to the stock base and runs `hermes update --channel stable`. It leaves Hermes' update prompts visible. If Hermes stays on the same release, the wrapper switches back to the patched branch. After a successful update, it applies the pinned patch on a new `local/tab-spinner-chime-<commit>` branch and keeps the previous branch available. Reopen Hermes and repeat the tab and bell checks from step 3. Use the forced TUI launch from step 3 if you need to rebuild the bundle.

If Hermes reports an update error, read its output before retrying. If the patch conflicts, the wrapper aborts the cherry-pick and leaves the new stable release checked out. I keep using the stock release until I have a compatible patch. Run the wrapper again after fixing a recoverable problem, such as missing Git identity. Run one update at a time, including any updates started from the app.

If the wrapper was killed and reports a leftover `tab-chime-update.lock`, confirm the wrapper and updater have both stopped. From the Hermes checkout, inspect `git status` and finish or abort any operation Git reports. Then clear the wrapper lock with `rmdir "$(git rev-parse --git-path tab-chime-update.lock)"` and retry.

Once the stable release includes the change, use the regular `hermes update` path from the stock checkout. The wrapper leaves upstream code checked out if it finds the pinned commit in the release or the cherry-pick is empty. If upstream ships a revised patch, check the release notes and verify the tab and bell on stock Hermes.

## 5. Remove the local patch

Close the patched Hermes sessions. From the source checkout, confirm `git status --short --branch` shows the patched branch with no pending changes, then detach at its parent. That is the stock release underneath the patch, including after a wrapper update.

```bash
git log -2 --oneline
git switch --detach HEAD^1
```

If you're removing the patch from the original v0.23.6 checkout and want to return to the named branch you recorded in step 1, switch to that branch. If the bell was off before, restore it with `hermes config set display.bell_on_complete false` in the same profile. If you use the TUI, repeat the forced rebuild from step 3 after switching back.
