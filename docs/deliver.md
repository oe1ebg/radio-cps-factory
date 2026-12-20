# Deliver a change: `rcf-deliver`

How to start a delivery run, answer its questions, read its result and continue it.
What happens inside a run is in [What a run does](architecture.md#what-a-run-does).

**Contents**

- [Start a run](#start-a-run)
  - [Seed files from another project](#seed-files-from-another-project), [Failing baseline](#failing-baseline)
- [Approve the specification](#approve-the-specification)
- [Follow a run](#follow-a-run)
- [Read the result](#read-the-result)
- [Continue an escalated run](#continue-an-escalated-run)
- [Resume or abandon a run](#resume-or-abandon-a-run)
- [See also](#see-also)

## Start a run

The project needs a policy and the machine needs its settings: see [Setup](setup.md).

```sh
archon workflow run --workflow oe1ebg/radio-cps-factory:rcf-deliver --project <project> --message "Describe the change"   # installed
archon workflow run --workflow rcf-deliver --project <project> --message "Describe the change"                         # linked
archon workflow answer --ref REF --choose approve --text "decision"     # token mode: when the specification needs the owner
# REF is the wait's ref, as `archon workflow attention RUN_ID` lists it
archon workflow abandon --run RUN_ID                # a failed run you will not resume
```

In App mode, approve, reject and resume through `archon serve` instead: its Console or its API ([Continue a run](setup.md#continue-a-run)).

A run can also start from a label on an issue: see [Issue intake](intake.md).

- Put everything the change needs into the request.
- The agents cannot open an issue tracker, and they must not read outside the project repository.
- A reference such as an issue number or another checkout gives them nothing.
- Paste the issue text, and the facts from other repositories, into the request.
- When something is missing, the specification stops with a question before code is written.

### Seed files from another project

To give the agents source files of another project, for example code the change adapts, name a seed:

```sh
archon workflow run --workflow rcf-deliver --project <project> --message "Describe the change" \
  --input seed=other-project@<full commit SHA> --input seed_paths='src/shell/**,schemas/*.json'
```

- The seed project must be a registered Archon project, listed in the policy's `seed_sources`.
- Both the input and the list may name it by its full key or by its name alone; a name must fit exactly one registered project.
- Before any agent starts, the gate copies exactly the matching regular files at that commit, from git objects and never from a working tree, into the run's artifacts.
- The agents can read the copy but cannot change it.
- `seed.json` records the project, the commit and a sha256 per file.
- `finish` removes the copy, and so does a stop at the specification; `seed.json` stays.
- Any other cancelled run skips `finish` and keeps the copy in its run artifacts.
- A run from an issue names the seed in the issue's `Seed:` and `Seed paths:` lines instead ([Seed lines](intake.md#seed-lines)).
- The agents take only radio-neutral code from a seed.
- The diff leak filter and the deny lists apply as usual.

### Failing baseline

Before any agent starts, the baseline gate runs the project's checks on the untouched base commit. When a check already fails there, the run stops and names the check and its log. An adopted run first runs the failing checks again on the merge of the target; a check that passes there is recorded as `fixed_on_target` and does not stop the run ([baseline](architecture.md#4-baseline)).

For an order that repairs the target from an issue, name the failing checks in a line of the issue body ([Failing baseline checks](intake.md#failing-baseline-checks)):

```text
Baseline failing: audit
```

Only the named checks may fail on the base commit. The specification review asks you to approve them, the run is ready only when they pass, and the PR body names the repaired checks.

For a run that you start by hand, go on with the failing baseline:

```sh
archon workflow run --workflow rcf-deliver --project <project> --message "Fix the failing check" --input baseline=continue
```

- The run state then records the failing check IDs, and each round's brief names them.
- The checkpoint still decides every verdict.
- `continue` is the only value; leave the input empty otherwise.

## Approve the specification

The owner is asked when the specification has questions, decisions, new dependencies or safety paths, when it needs a radio session, when checks named in the issue fail on the base commit, or when the order is large.

| The specification | The owner can |
| --- | --- |
| has questions | answer in the approval text; the specification is reworked with the answers |
| needs approval | approve; reject with text to get a reworked specification; reject without text to stop |

```sh
archon workflow answer --ref REF --choose approve --text "decision"          # token mode
archon workflow answer --ref REF --choose reject --text "what to change"     # token mode
# REF is the wait's ref, as `archon workflow attention RUN_ID` lists it
```

In App mode, approve or reject in the Console of `archon serve`, or through its API ([Continue a run](setup.md#continue-a-run) names the request bodies). Through the API (`POST /api/attention/answer`), the reject text is the `text` field; a reject without `text` stops the run.

The specification review and the path review declare the two decisions `approve` and `reject`, each with what it does.

The specification review shows a short plain ask of at most 1500 characters ([Ask format](architecture.md#ask-format)). It ends with `Full detail:` and a link to the full specification, posted on the issue for a product project from an issue, or `run artifact 00-specification.md` in the run's artifacts. Your approval binds to the full specification's digest.

At most 3 reworks. The full rules are in [the specification step](architecture.md#6-specification). Later in the run the owner may also be asked for [more paths](architecture.md#blocked-implementer), about [kept code review findings](architecture.md#code-review) or for the [radio session](architecture.md#physical-radio).

## Follow a run

Follow runs with `archon workflow attention --notices --since 24h`, run in the project's checkout.
From elsewhere, add `--project <owner/name>`, or `--all` for every project: without either, the command lists only the current directory's project.

Besides the waits (specification review, path review, radio session), each run posts one notice per event, labelled `stage`, `status` and, for rounds, `round`:

- the specification decision;
- each round's verdict;
- the publication, with the PR link;
- the escalation, which also ends the run.

A notice says what happened in status words and counts. It never carries oracle content or file contents.
A resumed node does not repeat a notice, and a notice that cannot be sent never fails a gate.

## Read the result

- A ready candidate is published as the policy key `publication` says: by default as a draft PR; with `push` the branch is pushed without a PR; with `none` it stays local. When a PR leaves draft is in [Publish](architecture.md#10-publish).
- Otherwise the run sends an escalation notice with the reason and ends cancelled; nothing is pushed ([Escalation](architecture.md#escalation)).

Evidence is in the run's artifacts: `00-specification.md`, `approved-spec.json`, `oracle/`, `rounds/<n>/` (brief, checkpoint, check logs, QA tests and results, `review/` with the reviewed diff, findings and report, verdict), `pr-body.md`, `publication.json`.

Read them with `archon workflow artifacts RUN_ID`. Archon removes them after a time: see [retention](setup.md#update-archon-or-the-pack).

- Check results bind to the commit and to the git-ignored files in the run checkout, such as build output and caches.
- A check can pass or fail because of such a file.
- The gate keeps them on purpose, for speed, and does not clean them between rounds.

## Continue an escalated run

- To continue an escalated run, start a new run from its kept branch: `--input target_ref=refs/heads/<branch>`.
- In App mode, [start the new run through the API](setup.md#start-a-run-through-the-api) with the same inputs. The kept branch of a run that was started so is its run branch, `archon/task-rcf-deliver-<id>`, not `archon/task-web-worker-<n>`.
- Init checks that the ref exists and decides the PR base.
- If the branch is on the remote, the PR goes to it.
- If it exists only here, the PR goes to `target_branch` and carries that branch's commits; the rounds then merge the current `target_branch`, as for any run, so the candidate contains it, including its owner changes to protected paths.
- The specification review then asks for approval and says so, and the PR body names the branch and the number of carried commits.
- The leak filter scans every commit the PR carries.
- The [code review](architecture.md#code-review) reads only what the new run changes. It does not read the earlier run's commits or its findings: name each finding to repair in the request.

### Reuse an approved specification

By default the new run writes a new specification. When the request has not changed, reuse the earlier run's approved specification and save the specification agent (`reuse_spec=<run ID>`):

```sh
archon workflow run --workflow rcf-deliver --project <project> --message "Same request as before" \
  --input target_ref=refs/heads/<branch> --input reuse_spec=<earlier run ID>
```

- With `target_ref`, the run continues the earlier run's branch.
- Without it, the run starts from `target_branch` like a new run and implements the approved specification again: use this when the earlier run left no branch.
- When init or the baseline refuses the reuse (see below), start the run without `reuse_spec`.
- A reused specification asks the owner nothing: the earlier approval, with the owner's text and path approvals, stands.
- The run's `00-specification.md` says so.

**What init checks**

Init checks the earlier run before any agent starts, in `Gates.reuse_spec`:

1. The run's state document `rcf/orders/<run ID>` exists in this project (state is per project) and records an `approved_spec_digest` and who approved (`approval`).
2. `approved-spec.json` of that run, read with `archon workflow artifacts <run ID> approved-spec.json`, hashes to that digest. Archon 0.19 removes the artifacts of runs that ended more than `retention.days` ago (default 14), so only a run inside that window can be reused; an older one is refused with that reason.
3. The specification gate runs again on it with the current policy and spec file: spec IDs, protected paths, safety rules, size limits, the leak filter, and the owner's text. The derived `safety` and `radio_checks` must equal the approved ones. Paths the owner approved later must not be protected now.
4. Every reason for owner approval that the gate gives now must be among the reasons the earlier run recorded in its `spec_check` state. The PR-carry reason is excluded: the owner chose it with `target_ref`. A new reason stops the run; the owner starts it again without `reuse_spec`. A reuse never opens an approval wait and never replaces a decision.

- On success the gate writes the same `approved-spec.json` (same digest, with `owner_decision`, `owner_answers` and `path_approvals`), records `approval.reused_from` and the PASS decision, and adds a note to `00-specification.md`.
- `spec-decide` then returns PASS in the first iteration, so the `specification`, `spec-check` and `spec-review` nodes are skipped by their existing `when` and dependencies.
- Any refusal of these checks fails the `init` node with its reason.
- One more check follows after the checks ran, at the `baseline` node: when a check named in the issue fails on the base commit and the reused specification did not show it (`baseline_failing_allowed`), that node stops the run.

## Resume or abandon a run

| State of the run | What to do |
| --- | --- |
| A node failed (preflight, an agent error, a gate error) | Fix the cause and resume it: through `archon serve` in App mode, `archon workflow resume --run <run>` in token mode ([Continue a run](setup.md#continue-a-run)). Or `archon workflow abandon --run <run>` ([Failed node](architecture.md#failed-node)). |
| The provider's usage or rate limit failed | Archon resumes the run itself when the limit resets; else resume it: through `archon serve` in App mode, `archon workflow resume --run <run>` in token mode ([Continue a run](setup.md#continue-a-run), [Provider limit](architecture.md#provider-limit)). |
| Escalated (cancelled) | [Continue with a new run](#continue-an-escalated-run). |
| Cancelled by hand | It skips `finish`. `archon workflow abandon --run <run>` removes its worktree and keeps its branch ([No leftover worktrees](architecture.md#no-leftover-worktrees)). |

## See also

- [What a run does](architecture.md#what-a-run-does)
- [Project policy](policy.md)
- [Setup](setup.md)
- [Issue intake](intake.md)
- [Glossary](glossary.md)
