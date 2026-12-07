# Review lens conduct

This repository's additions to the SDLC pack's default review lens conduct. A lens reads the default first and this file after it.

The default already says: never write in the checkout under review, and try a mutation in a scratch worktree. These rules make a command that misses the scratch worktree fail, instead of writing into the checkout. A write in the checkout fails the whole review round, with the work of every lens that ran beside yours.

- **Name the worktree in every command.** Keep its absolute path in a variable, for example `W`. Write commands use it explicitly: `git -C "$W" ...`, `sed -i '' ... "$W/<path>"`, `python3 ... "$W/..."`. Never rely on an earlier `cd`: each shell call may start in the checkout.
- **Check before every write.** Start each command that writes with `[ -n "$W" ] && [ "$(git -C "$W" rev-parse --show-toplevel)" -ef "$W" ] || exit 1`. When the check fails, stop; do not retry in the current folder.
- **Never use a relative path for a write.** `sed -i`, `>`, `git checkout -- <file>`, `git apply` and `git stash` always get a path under `$W`.
- **If you wrote in the checkout by mistake,** say so in your report and name the file. Do not revert it: the round is already lost, and a revert can hide a sibling's change.
