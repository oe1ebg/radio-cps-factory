---
groups:
  - name: "Refresh"
    blurb: "Merges the target branch into the open factory PRs that are behind it, signs, checks and pushes without force."
    kind: "merge"
    stages: [rcf-refresh]
words:
  run: "refresh run"
exit: rcf-refresh
---

# How the refresh works

This pack keeps the open factory PRs current with their target branch. It has one station, `rcf-refresh`.

A refresh run starts on a merge or on a timer, in a project that opted in with `refresh_prs`.
For each open factory PR that is behind its target, the gate merges the target into the PR's branch with a normal merge commit, signs it, runs the project's checks and pushes without force.
A PR that does not merge cleanly gets the label `factory:conflict` and is left to its owner. A PR that cannot be refreshed in this run waits for the next one.
The run never rebases, never rewrites history and never merges a PR into the target.
Only one refresh runs at a time. A run that finds the lock held, or a project that has not opted in, does nothing and records nothing.

The Console card counts the PRs refreshed, the PRs labelled and the PRs left for the next refresh. These are numbers that the refresh gate records.

The rules are in the delivery pack's `docs/architecture.md`, section "Refresh of open PRs".
