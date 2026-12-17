# Agent instructions: radio-cps-factory

This repository holds two Archon workflow packs (Archon 0.19): a delivery process for radio programming software (CPS) built from reverse-engineering oracles. It is not a target project. Read [README.md](README.md) and [docs/architecture.md](docs/architecture.md) before you change behavior.

## Keep project, machine and oracle details out

- Never add project names, absolute paths, usernames, email addresses, credentials, signing keys or machine settings. Those belong to the target project (its descriptor and instructions) or to the local installation (`~/.archon/`). A descriptor names variables, never values, and nothing outside its project.
- Radio manufacturers may be named. Oracle content may not: vendor tool names, captures, personal data from radio memories, or how something was found. Not in code, tests, fixtures, docs or commit messages. Test data for the leak filter uses invented names.
- Do not assume a language, layout or test framework. Project checks come from the target's policy as argv arrays.
- Run evidence (run IDs, artifacts, reports) stays on the machine that produced it.

## Layout

- The repository holds two packs. The root is the delivery pack (delivery, oracle, bench, analysis, triage, land queue), with `archon-plugin.json`. `packs/radio-cps-refresh/` is the refresh pack (`rcf-refresh`), registered only where `refresh_prs` is true. A pack binding names only its own pack's entrypoints (Archon 0.19), so a workflow that a binding joins to another one stays in the same pack.
- Each workflow lives in `<name>/<name>.yaml` with its `commands/` and `scripts/`; a folder with exactly one direct YAML file is a workflow, so keep YAML files out of `tests/`, `docs/` and `tools/`.
- `profiles/` holds the profile of each kind of project (`profiles/<kind>/rcf.json`, or `profiles/<kind>/factory/` for the Software Factory), and `tools/factory_bindings.py` binds the repositories that have `.archon/factory.json`. See [docs/profiles.md](docs/profiles.md).
- Each pack holds its own regular-file copy of `.shared` and `profiles/`: a pack is installed and frozen alone, and plugin install refuses symlinks. The refresh pack's copy is generated; after every `.shared` change run `rsync -a --delete --exclude __pycache__ --exclude '*.pyc' --exclude /metric-views.json .shared/ packs/radio-cps-refresh/.shared/` (each pack keeps its own `.shared/metric-views.json`, so the sync leaves it out), and after every `profiles/` change `rsync -a --delete profiles/ packs/radio-cps-refresh/profiles/` (`tests/test_rcf_contracts.py` checks both).
- `.shared/skills/plain-technical-english/` holds the frozen plain-technical-english skill. The `denials` gate copies it into the checkout's `.claude/skills/` for the agent nodes that name it (optional), and finish removes it. The `.shared` rsync above copies it to the refresh pack.
- `.shared/rcf.py` holds every gate, `.shared/leakguard.py` the leak filter, `.shared/bridge.ts` runs a gate action from a script node.
- `tools/` holds helpers that run outside workflows.

## Rules for changes

- Gates decide; agents propose. Never let a stage pass on an agent's claim alone. Bind evidence to the approved specification and the exact commit, and fail closed.
- No step of this repository's workflows merges a PR, rebases, force-pushes, rewrites history or uses a human signing key. Merging happens only in the Software Factory's land stage, for a project bound to a Software Factory profile with `land_gate: policy`: a maintainer's approving review is the decision to merge, and the factory merges only what the profile's land policy allows, never with force and never past the branch rules. Where the branch rules require the merge queue, the pack's land-queue workflow, run by archon serve as the factory's GitHub App, puts what the land policy allows into the queue ([Merge queue step](docs/profiles.md#merge-queue-step)). Commits and merge commits use the automation identity. Publishing happens only after the gates pass, never with force, never to the target branch.
- Nothing from an oracle leaves the machine unfiltered. Two exceptions, both only with a bench batch that the owner approved. The input files of its VM steps go to the bench host and the VM ([docs/bench.md](docs/bench.md#inputs)). When the batch uses `{checkout}`, the repository at the run's start commit, with its history, goes to the bench host only ([docs/bench.md](docs/bench.md#checkout)). The leak filter withholds; it never redacts. Its findings carry reason codes, never the matched text.
- Commands the gates run never get device access unless the project policy allows it.
- Do not create worktrees in a gate. Anything a run creates, the run removes, including after a failure.
- Keep authoritative state in native `archon state` documents and reports in run artifacts. Do not add a second database or scheduler.
- Prefer Archon features over custom code. Check behavior against the installed Archon version and its documentation, not examples from memory.
- Role prompts (`commands/*.md`) must match what the gates accept. Every `$node.output.field` a prompt uses must be declared in that node's `output_format` (`tests/test_rcf_contracts.py` checks this).
- Every node has `display:` words (`label`, `text`), and each step is on exactly one card of its workflow's `display.phases` (a loop body node as `<group>.<node>`). Archon's Console shows them; the engine never reads them. `tests/test_rcf_contracts.py` checks both.
- Write prompts and docs in plain technical English: short, active sentences, one term per thing.

## Before you commit

`tools/ci.sh` runs all of these checks, the same way CI does (`.github/workflows/ci.yml`, on macOS and Ubuntu; the merge queue runs Ubuntu only, macOS runs on the PR and after the merge). It needs `python3`, `bun`, `git` and `archon` on `PATH`. The steps it runs:

```sh
python3 tools/run_tests.py   # the tests of `python3 -m unittest discover -s tests`, one worker per CPU
# Every workflow: each folder <name> with <name>/<name>.yaml. With this checkout linked (tools/rcf_release.py --dev):
for f in */*.yaml packs/*/*/*.yaml; do w=$(basename "$f" .yaml); [ "$(basename "$(dirname "$f")")" = "$w" ] && archon validate workflows "$w"; done
# Dry-run fixtures (<workflow>/fixtures/*.stubs.yaml) of every workflow. Run them on a copy of the pack, not behind the --dev link.
copy=$(mktemp -d) && git -C "$copy" init -q && mkdir -p "$copy/.archon/workflows/rcf" \
  && cp -R archon-plugin.json how-it-works.md .pack .shared docs profiles "$copy/.archon/workflows/rcf/" \
  && for f in */*.yaml; do w=${f%%/*}; [ "$f" = "$w/$w.yaml" ] && cp -R "$w" "$copy/.archon/workflows/rcf/"; done \
  && mkdir -p "$copy/.archon/workflows/rcf-refresh" && cp -R packs/radio-cps-refresh/. "$copy/.archon/workflows/rcf-refresh/" \
  && archon --cwd "$copy" workflow test; rm -rf "$copy"
```

`archon workflow test` must list every fixture as passed. `No dry-run fixtures found` is not a pass.

Add a test for every new gate rule, including the failure case.

A change to a workflow's wiring needs a dry-run fixture that reaches the changed path. Give no stub to a node the path must not reach: Archon fails a fixture that reaches a node without a stub. Break the wiring once and check that the fixture fails.

A dry run does not reach the oracle fan-out (a `workflow:` node fails a dry run by design). It does not run the scripts and does not check their `with:` values. It cannot show a failed node ending the run: there, `finish` and `result` fail only when they really run. A wiring change there also needs a live run on a disposable test project.

## Git

- Work on a branch, never directly on `main`. Use Conventional Commits.
- Commits are signed. Ask the owner before you commit, push or open a PR. Never merge by hand or from an rcf workflow. The Software Factory's land stage merges under the rule above. Exception (owner decision 2026-12-17): when the owner approves the merge of a named PR directly in the dialog of the coordinating session, that session may put the PR in the merge queue, with green required checks and never with admin rights.
- Exception: this repository is built by the Archon Software Factory with the `pack` profile (`.archon/factory.json`). A build starts from the `factory` label, added by an account with write access to the repository. That label is the approval: the run commits with the automation identity, pushes its own branch and opens a pull request. It merges only in its land stage, or through the merge queue step, under the rule in "Rules for changes"; a change to a protected path of the profile always waits for a person.
- Close issues through the PR that resolves them: put `Fixes #<n>` in the PR body, one per issue, so the merge closes them. Use `Refs #<n>` for a PR that only helps. When a PR fixes a finding that has no issue yet, open the issue first, then link it. Close an issue by hand only when it needs no code change, with a comment that says why.
