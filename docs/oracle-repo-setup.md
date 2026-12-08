# Set up an oracle repository

An oracle repository is a reverse-engineering repository. This guide lists what to set up in it and on the machine, for the factory and for CI. The linked documents hold the rules.

## Which workflows a repository needs

| Workflow | What it does | The policy needs |
| --- | --- | --- |
| `rcf-analyze` | Answers one reverse-engineering question from vendor data ([Analysis](analyze.md)). With `analyze.publication` `"local"` (the default) it commits on the run's branch and pushes nothing. With `"pull-request"` it pushes and opens a draft PR ([Publication](analyze.md#publication)). | the `analyze` key |
| `rcf-deliver` | Builds a change into a draft PR. Its checks gate marks the PR ready when its conditions hold ([What a run does](../README.md#what-a-run-does), step 7). The owner merges. | `schema_version`, `checks`, `qa_allowed_executables` |
| `rcf-bench` | Runs one approved batch of work on the bench ([Bench](bench.md)). | the `bench` key |

The policy is `.archon/radio-cps-factory.json` ([Project policy](architecture.md#project-policy-archonradio-cps-factoryjson)). Set up only the workflows the repository needs.

The label `archon-triage` on an issue starts `rcf-triage`, which routes the issue to one of the three or to the owner. The labels `factory:deliver`, `factory:analyze` and `factory:bench` start their workflow directly ([Triage with archon-triage](intake.md#triage-with-archon-triage)).

## All workflows

- [ ] List the policy file in `protected_paths`, so that only the owner changes it.
- [ ] Git tracks neither `.claude/settings.json` nor `.claude/.gitignore`. The gates write the agents' read denials there.

## rcf-analyze checklist

- [ ] The data folder follows the [Data folder layout](analyze.md#data-folder-layout).
- [ ] The vendor files are listed with their hashes (`MANIFEST.sha256` of that layout), without private file names.
- [ ] The repository records what is not decoded yet, and has a coverage command, for example `tools/coverage.py`. The pack holds neither and defines no format for the record. It defines only the output of `analyze.coverage` ([Policy](analyze.md#policy-analyze-key-in-archonradio-cps-factoryjson)).
- [ ] The `analyze` key is set ([Policy](analyze.md#policy-analyze-key-in-archonradio-cps-factoryjson)), with `publication` chosen.
- [ ] The `grading` globs match the repository's evidence. They are relative to the data folder ([Grading](analyze.md#grading)).
- [ ] Git does not track `.rcf-analyze/`.
- [ ] The image of `rea_image` is on the machine, pulled by its digest. A run never pulls.

## rcf-deliver keys

Set these beside the three required keys. The [policy table](architecture.md#project-policy-archonradio-cps-factoryjson) gives their rules and defaults.

- [ ] `spec_file` and `requirement_pattern`: where the requirement IDs are.
- [ ] `checks`: the repository's test commands.
- [ ] `protected_paths` and `safety_paths`.
- [ ] `stack`: whether a run stacks on the open delivery PRs.
- [ ] `ci_checks: false` only for a repository without CI, for example a private repository without GitHub Actions. Without it, a PR with no check stays a draft.

## CI checklist

This is what an oracle repository should do. No gate of the pack checks the CI configuration.

- [ ] CI runs on pull requests, drafts included, and on pushes to the target branch. A delivery PR leaves draft only after its checks passed ([CI on drafts](architecture.md#what-a-run-does)).
- [ ] The workflow's permissions are read-only unless a step needs more.
- [ ] Every action is pinned to a full commit SHA.
- [ ] CI runs the same test command as the policy's `checks`, and the coverage command.
- [ ] Tests run without vendor data: a test that needs it skips when the data variable (`analyze.data_env`) is not set.
- [ ] CI checks that generated files are fresh.
- [ ] CI uses no secrets.

## Labels and bindings

- [ ] Create the labels with `tools/rcf_labels.py`, run from this pack's checkout ([Run it on a repository](labels.md#run-it-on-a-repository)).
- [ ] Remove an SDLC intake binding on `archon-triage` from the repository first ([Triage setup](intake.md#setup)).
- [ ] Write and register the bindings with the `archon pack bindings … --labellers` steps of [Setup for a target repository](intake.md#setup-for-a-target-repository).

## Machine setup (owner)

- [ ] Archon, the pack and the automation signing identity are installed ([Install](../README.md#install)).
- [ ] `~/.archon/.env` holds the variables below. Their values never go into a repository.
  - `FACTORY_SIGNING_CONFIG`.
  - `FACTORY_GH_TOKEN`, optional: the token of the automation account. [Install](../README.md#install) gives its scopes and the remote URL it needs.
  - Each variable the policy names: `analyze.data_env`, the deny lists, the oracle sources and runners, the radio ports.
  - For the bench: the [bench variables](bench.md#machine-settings-archonenv).
- [ ] `archon serve` and the wake watcher (`archon workflow wake --watch`) were restarted after the last change of that file.
- [ ] For `rcf-analyze`: `podman` is installed ([Machine](analyze.md#machine)).
- [ ] The triggers and bindings of [Labels and bindings](#labels-and-bindings) are registered, and `archon trigger check` passes.
- [ ] The automation account is a collaborator of the repository with write access, for labels, pushes and pull requests.

## Check

1. Start a first analysis run:

   ```sh
   archon --cwd /path/to/oracle-repo workflow run rcf-analyze "The question"
   ```

   Its preflight passes: `archon workflow artifacts RUN_ID preflight.json` shows `"ready": true`. Otherwise `problems` says what to correct.
2. Add `archon-triage` to a first issue. The issue gets a triage comment with a route ([Comment](intake.md#comment)).

An installed pack runs as `oe1ebg/radio-cps-factory:rcf-analyze` ([Run](../README.md#run)).
