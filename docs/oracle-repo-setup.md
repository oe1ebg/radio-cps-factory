# Set up an oracle repository

An oracle repository is a reverse-engineering repository, where `rcf-bench` and `rcf-analyze` run.
This guide lists what to set up in it and on the machine, for the factory and for CI. The linked documents hold the rules.

**Contents**

- [Which workflows a repository needs](#which-workflows-a-repository-needs)
- [All workflows](#all-workflows)
- [rcf-analyze checklist](#rcf-analyze-checklist)
- [rcf-bench checklist](#rcf-bench-checklist)
- [rcf-deliver keys](#rcf-deliver-keys)
- [As the oracle of a product repository](#as-the-oracle-of-a-product-repository)
- [CI checklist](#ci-checklist)
- [Labels and bindings](#labels-and-bindings)
- [Machine setup (owner)](#machine-setup-owner)
- [Check](#check)
- [See also](#see-also)

## Which workflows a repository needs

| Workflow | What it does | The policy needs |
| --- | --- | --- |
| `rcf-analyze` | Answers one reverse-engineering question from vendor data ([Analysis](analyze.md)). With `analyze.publication` `"local"` (the default) it commits on the run's branch and pushes nothing. With `"pull-request"` it pushes and opens a draft PR ([Publication](analyze.md#publication)). | the `analyze` key |
| `rcf-deliver` | Builds a change into a draft PR (by default; the policy key `publication`). Its checks gate marks the PR ready when its conditions hold ([Publish](architecture.md#10-publish)). The owner merges. | `schema_version`, `checks`, `qa_allowed_executables` |
| `rcf-bench` | Runs one approved batch of work on the bench ([Bench](bench.md)). | the `bench` key |

The policy is the descriptor `.archon/factory.json` merged over its profile ([Descriptor and profiles](policy.md#descriptor-and-profiles)); a project that has not moved still uses `.archon/radio-cps-factory.json` ([Project policy](policy.md#project-policy-archonradio-cps-factoryjson)). Set up only the workflows the repository needs.

The label `factory:triage` on an issue starts `rcf-triage`, which routes the issue to one of the three or to the owner. The labels `factory:deliver`, `factory:analyze` and `factory:bench` start their workflow directly ([Triage with factory:triage](intake.md#triage-with-factorytriage)).

## All workflows

1. [ ] Protect the policy file, so that only the owner changes it. The descriptor is protected by default; list the old policy file in `protected_paths` while you still use it.
2. [ ] Git tracks neither `.claude/settings.json` nor `.claude/.gitignore`. The gates write the agents' read denials there.

## rcf-analyze checklist

1. [ ] The data folder follows the [Data folder layout](analyze.md#data-folder-layout).
2. [ ] The vendor files are listed with their hashes (`MANIFEST.sha256` of that layout), without private file names.
3. [ ] The repository records what is not decoded yet, and has a coverage command, for example `tools/coverage.py`. The pack holds neither and defines no format for the record. It defines only the output of `analyze.coverage` ([Analyze key](policy.md#analyze-key-analyze)).
4. [ ] The `analyze` key is set ([Analyze key](policy.md#analyze-key-analyze)), with `publication` chosen: `local` (default) or `pull-request`. With `pull-request`, one result PR is open at a time (with `lock: "topic"`, one per topic), and a run needs `gh`, push access and Archon's forge config ([Publication](analyze.md#publication), [Machine setup](setup.md#machine-setup) step 7).
5. [ ] The `grading` globs match the repository's evidence. They are relative to the data folder ([Grading](analyze.md#grading)).
6. [ ] Git does not track `.rcf-analyze/`.
7. [ ] The image of `rea_image` is on the machine, pulled by its digest. A run never pulls.

## rcf-bench checklist

1. [ ] The `bench` key is set ([Bench key](policy.md#bench-key-bench)).
2. [ ] The VM is set up ([Set up the VM](bench-agent.md#set-up-the-vm-once)).

## rcf-deliver keys

The [policy table](policy.md#project-policy-archonradio-cps-factoryjson) gives the rules and defaults of these keys.

1. [ ] `spec_file` (one file) or [`spec_files`](policy.md#project-policy-archonradio-cps-factoryjson) (globs, for OpenSpec), and `requirement_pattern`: where the requirement IDs are.
2. [ ] `checks`: the repository's test commands.
3. [ ] `protected_paths` and `safety_paths`.
4. [ ] `stack`: whether a run stacks on the open delivery PRs.
5. [ ] `ci_checks: false` only for a repository without CI, for example a private repository without GitHub Actions. Without it, a PR with no check stays a draft.

## As the oracle of a product repository

1. [ ] The product repository's policy names this oracle's source with `source_env`, and holds no path of it.
2. [ ] Optional: `runner_env` names the variable with the oracle's own command. It applies only where a check holds the argument `{oracle_runner}`.
3. [ ] Oracle checks run in the product checkout. Only a check whose command names `{oracle}` gets a temporary copy of the oracle, passed as a path ([`oracle_checks` and `oracles`](policy.md#project-policy-archonradio-cps-factoryjson)).

## CI checklist

This is what an oracle repository should do. No gate of the pack checks the CI configuration.

1. [ ] CI runs on pull requests, drafts included, and on pushes to the target branch. A delivery PR leaves draft only after its checks passed ([CI on drafts](architecture.md#ci-on-drafts)).
2. [ ] The workflow's permissions are read-only unless a step needs more.
3. [ ] Every action is pinned to a full commit SHA.
4. [ ] CI runs the same test commands as the policy's `checks` and `analyze.checks`, whichever the repository has, and the coverage command.
5. [ ] Tests run without vendor data: a test that needs it skips when the data variable (`analyze.data_env`) is not set.
6. [ ] CI checks that generated files are fresh.
7. [ ] CI uses no secrets.

## Labels and bindings

1. [ ] Create the labels with `tools/rcf_labels.py`, run from this pack's checkout ([Run it on a repository](labels.md#run-it-on-a-repository)).
2. [ ] Write and register the delivery pack's bindings with `tools/factory_bindings.py` or the `archon pack bindings` steps of [Setup for a target repository](intake.md#setup-for-a-target-repository).

## Machine setup (owner)

1. [ ] Archon, the pack and the automation signing identity are installed ([Machine setup](setup.md#machine-setup)).
2. [ ] `~/.archon/.env` holds the variables below. Their values never go into a repository.
   - `FACTORY_SIGNING_CONFIG`.
   - `FACTORY_GH_TOKEN`, optional: the token of the automation account (or the GitHub App settings of [Machine setup](setup.md#machine-setup), step 6). [Machine setup](setup.md#machine-setup) gives its scopes and the remote URL it needs.
   - Each variable the policy names.
   - For the bench: the [bench variables](bench.md#machine-settings-archonenv).
3. [ ] `archon serve` and, in token mode, the wake watcher (`archon workflow wake --watch`) were restarted after the last change of that file.
4. [ ] For `rcf-analyze`: `podman` is installed ([Machine](analyze.md#machine)).
5. [ ] The triggers and bindings of [Labels and bindings](#labels-and-bindings) are registered, and `archon trigger check` passes.
6. [ ] The automation account is a collaborator of the repository with write access (or the App is installed on it), for labels, pushes and pull requests.
7. [ ] With `publication: "pull-request"`: Archon's forge is configured ([Machine setup](setup.md#machine-setup), step 7).

## Check

1. Start a first analysis run:

   ```sh
   archon workflow run --workflow rcf-analyze --project <project> --message "The question"
   ```

   Its preflight passes: `archon workflow artifacts RUN_ID preflight.json` shows `"ready": true`. Otherwise `problems` says what to correct.
   A repository without the `analyze` key starts a [bench batch](bench.md#run-a-batch) instead.
2. Add `factory:triage` to a first issue. The issue gets a triage comment with a route ([Comment](intake.md#comment)).

An installed pack runs as `oe1ebg/radio-cps-factory:rcf-analyze` ([Run](../README.md#run)).

## See also

- [Setup](setup.md)
- [Project policy](policy.md)
- [Analysis](analyze.md)
- [Bench](bench.md) and [VM setup](bench-agent.md)
- [Issue intake](intake.md)
- [Glossary](glossary.md)
