# Issue intake: start a run from a label

A label on an issue starts a run; `factory:triage` routes the issue first.
Setup, the checks on the issue, triage and the comments back on the issue.

**Contents**

- [Overview](#overview)
- [What the pack gives](#what-the-pack-gives)
- [Setup for a target repository](#setup-for-a-target-repository)
- [Breaking change: entrypoint names](#breaking-change-entrypoint-names)
- [Who may start a run](#who-may-start-a-run)
- [What the gate checks](#what-the-gate-checks)
- [Failing baseline checks](#failing-baseline-checks)
- [Seed lines](#seed-lines)
- [Question kind line](#question-kind-line)
- [Triage with factory:triage](#triage-with-factorytriage)
- [The delivery PR closes the issue](#the-delivery-pr-closes-the-issue)
- [Comments on the issue](#comments-on-the-issue)
- [What stays in Archon](#what-stays-in-archon)
- [Open points](#open-points)
- [See also](#see-also)

## Overview

- A label on an issue of the target repository starts `rcf-deliver`, `rcf-bench` or `rcf-analyze`.
- In an oracle repository, the label `factory:triage` starts `rcf-triage`, which routes the issue to one of them or to the owner (see [Triage with factory:triage](#triage-with-factorytriage)).
- The label only starts the run.
- Every approval stays in Archon: the specification review, the path review and the radio session of a delivery, the bench batch approval, the analysis bench sessions and the [stop of an analysis review](analyze.md#review).
- A run that started from an issue comments on that issue at fixed points (see [Comments on the issue](#comments-on-the-issue)).

## What the pack gives

| Workflow | Label | Input |
| --- | --- | --- |
| `rcf-deliver` | `factory:deliver` | `issue` (optional) |
| `rcf-bench` | `factory:bench` | `issue` (optional) |
| `rcf-analyze` | `factory:analyze` | `issue` (optional) |
| `rcf-triage` | `factory:triage` | `issue` (required) |

- `.pack/pack.yaml` declares one recommended label binding per workflow of this table: `label.changed`, action `added`, `subject.kind` `issue`, `label.name` the label, input `issue` from `subject.number`, item `issue-<number>`, `overlap: queue`. It starts nothing. Archon reads it with `archon pack bindings` (Archon docs: *Workflow Language, Pack bindings* and *CLI, pack bindings*).
- The binding names the workflow by its YAML name. The entrypoints of `archon-plugin.json` carry the same names, because `archon pack bindings` and `archon validate` refuse a binding for a workflow that no entrypoint lists.
- The `.shared/intake.py` gate (node `request`, after the read denials and before the first agent) turns the input into the request.

## Setup for a target repository

1. Create the labels `factory:triage`, `factory:deliver`, `factory:bench` and `factory:analyze` in the repository (`tools/rcf_labels.py`, [Issue labels](labels.md)).
2. Write and register the delivery pack's bindings, in every repository. `tools/factory_bindings.py` does this for every repository that has `.archon/factory.json` ([Profiles](profiles.md#binding-script)). By hand, start with `--dry-run`, which writes nothing and needs your user ID from `archon trigger whoami`:

   ```sh
   archon pack bindings radio-cps-factory --repo github.com/<owner>/<name> --run-as <user-id> --apply --dry-run
   archon pack bindings radio-cps-factory --repo github.com/<owner>/<name> --apply
   ```

   The bindings have no actor predicate: the `request` gate checks who added the label ([Who may start a run](#who-may-start-a-run)). `--apply` registers the pack's whole set: the three run-ended bindings of `rcf-triage`, the four label bindings, and the three item-title event bindings, which are for Software Factory repositories only (`tools/factory_bindings.py` leaves them out). Remove those three with `archon event remove <binding-id>`; later applies leave them out. An install without an event source gets one named `github` that polls GitHub. In App mode `archon serve` must be the process that observes the source; in token mode the wake watcher can be.
3. Only where the policy key `refresh_prs` is true, register the refresh pack the same way:

   ```sh
   archon pack bindings radio-cps-refresh --repo github.com/<owner>/<name> --run-as <user-id> --apply --dry-run
   archon pack bindings radio-cps-refresh --repo github.com/<owner>/<name> --apply
   ```

   Token mode: add `--schedule` to the `--apply` command (or run `archon trigger schedule install --config <refresh-schedule binding file>`) to install the timer. App mode: apply without `--schedule`. A timer's run gets no credential source, so it would fail every time; remove an installed timer with `archon trigger schedule remove --config <file>`. `refresh-after-merge`, which the server observes, keeps the PRs current there, and `tools/rcf_refresh.py` refreshes them on demand.

   It holds `refresh-after-merge` (an event binding) and `refresh-schedule` (a timer) of `rcf-refresh`, in their own pack because a pack binding may name only its own pack's workflows ([Refresh of open PRs](architecture.md#refresh-of-open-prs)).
4. Run `archon trigger check`.

Without `issue`, the workflows behave as before: the run's message is the request.

## Breaking change: entrypoint names

- The keys under `entrypoints` in `archon-plugin.json` changed from `deliver`, `oracle`, `bench` and `analyze` to `rcf-deliver`, `rcf-oracle`, `rcf-bench` and `rcf-analyze`.
- Archon 0.19 accepts a pack binding only for a workflow that the same pack lists as an entrypoint, whose YAML name is the entrypoint key.
- The label of `rcf-triage` is now `factory:triage`; it was `archon-triage`, which no workflow of this pack uses any more.
- `rcf-refresh` moved into the `radio-cps-refresh` pack (`oe1ebg/radio-cps-refresh:rcf-refresh` when installed), with its two bindings.
- An installed pack runs as `owner/plugin:<entrypoint key>`, so `oe1ebg/radio-cps-factory:deliver` is now `oe1ebg/radio-cps-factory:rcf-deliver`, and the same for the other three.
- A linked or project copy runs under the YAML name and does not change.

## Who may start a run

Anyone with write access to the repository. The `request` gate reads who added the label last, then asks the forge for that account's permission on the repository (`gh api repos/{owner}/{repo}/collaborators/<login>/permission`). The permission must be `admin` or `write` (GitHub reports the maintain role as `write`). Another permission refuses with `label_actor_not_writer`, and so does an App account (`<slug>[bot]`), which is no collaborator; an answer the gate cannot read, or a login of another shape, refuses with `issue_unreadable`. On an organization's repository, do not give anyone the triage role: it can add labels without write access, and the gate then refuses that person's label.

## What the gate checks

With `issue` set, the gate runs `gh issue view <n> --json number,title,body,state,labels,url` in the run's checkout. It fails the run with a reason code when:

| Code | Cause |
| --- | --- |
| `issue_invalid` | `issue` is not a positive whole number (no gh call) |
| `issue_unreadable` | `gh` fails, its answer is not valid, or it answers for another issue |
| `issue_not_open` | the issue state is not `OPEN` |
| `label_actor_not_writer` | the account that added the label has no write access to the repository |
| `label_missing` | neither the workflow's label nor `factory:triage` is on the issue now |
| `issue_empty` | the title or the body is empty |
| `issue_too_long` | the title is over 300 or the body over 20000 characters |
| `label_event_missing` | the issue's timeline has no event that added the label the gate checks (also when more than 100 label and rename events newer than it exist) |
| `issue_edited_after_label` | the body was last edited at or after the time the label was last added |
| `issue_renamed_after_label` | the title was changed at or after the time the label was last added |
| `baseline_line_invalid` | `rcf-deliver` only: the `Baseline failing:` line is given more than once, has an empty entry or names a check twice |
| `baseline_check_unknown` | `rcf-deliver` only: the line names a check the policy does not have (the message lists the policy's check IDs) |
| `seed_line_invalid` | `rcf-deliver` only: a `Seed:` line without a `Seed paths:` line or the reverse, a line given more than once, an empty value or an empty path entry ([Seed lines](#seed-lines)) |
| `kind_line_invalid` | `rcf-analyze` only: the `Question kind:` line is given more than once, or its value is not `protocol` or `ui-workflow` ([Question kind line](#question-kind-line)) |
| `ui_workflow_not_admitted` | `rcf-analyze` only: the request asks a `ui-workflow` question, and the policy has no `analyze.ui_workflow` key |

When the gate accepts the issue, it sets the title of the run's item from the issue title, with the workflow as its kind ([Item titles](profiles.md#item-titles)). A title that cannot be set never fails the gate.

### Why the history is checked

- A stranger can open an issue, the owner reads it and adds the label, and the author can then edit the body.
- The label approves the text as it was when the owner added it.
- After the checks above, the gate makes one read-only `gh api graphql` call for the issue's `lastEditedAt` (body edits) and its `LABELED_EVENT` and `RENAMED_TITLE_EVENT` items.
- It checks one label: the workflow's own label when it is on the issue, else `factory:triage`.
- It takes the newest event that added that label as the approval, and refuses when the body or the title changed at or after it.
- A tie is a refusal, because the order is then unknown.
- A malformed answer is `issue_unreadable`; the gate fails closed on doubt.
- The node's output records the approval as `label_actor` (the login that added the label) and `labeled_at`, and both are empty without an issue.
- The edit check cannot see a change made after the gate has read the issue; the window is the time between the two calls.

The message holds the code and a fixed sentence, never text of the issue.

The request is `# <title>`, a blank line, and the body. The node `request` returns it in `request`, with `issue` and `source` (`message` or `issue`). The prompts of the agents read `$request.output.request`. They never read `$ARGUMENTS` or the tracker. In `rcf-deliver` the node `request` runs after the read denials and before the baseline, so before the oracle questions (the first agent). Every other node follows from there.

The label may be removed after the start and before the gate runs; the run then fails with `label_missing`. A resumed run does not read the issue again, because Archon keeps the completed node.

## Failing baseline checks

An outside event can make a check fail on the base commit without any commit of the project. `rcf-deliver` then stops at the baseline. To start a run that repairs it, name the checks in a line of the issue body:

```text
Baseline failing: audit, unit
```

- The line starts with `Baseline failing:` (spaces or tabs before it are allowed; the label's case does not matter).
- Then one or more check IDs, separated by commas. Each ID is written exactly as in the policy, once, and may stand in backticks.
- The IDs are those of the policy's `checks` and of the oracles' checks.
- A body has at most one such line. A line in a code block counts too.

The request gate reads the line from the text the label approved. A typed message is not read.

The baseline lets only the named checks fail, the owner approves them at the specification review, and the run is ready only when every check passes ([Baseline](architecture.md#4-baseline)).

A named check that passes on the base commit changes nothing. A named check that gave no result there (for example an oracle check whose oracle is not available) stops the run.

A command that is missing on the machine can still end with an exit code; it then counts as failing, so read its log before you approve.

## Seed lines

A label-started `rcf-deliver` run has no run inputs other than `issue`. To give it a [seed](deliver.md#seed-files-from-another-project), name it in two lines of the issue body:

```text
Seed: other-project@<full commit SHA>
Seed paths: src/shell/**, schemas/*.json
```

- `Seed:` takes what the input `seed` takes, and `Seed paths:` what the input `seed_paths` takes, with commas between the entries. A value may stand in backticks.
- Both lines come together, once each. The labels' case does not matter, and spaces or tabs before them are allowed. A line in a code block counts too.
- The request gate reads the lines from the text the label approved, before any agent starts. It exports the seed with the same checks as the inputs: the policy's `seed_sources`, a full commit SHA, files that exist at that commit, and the file and size limits. A refused seed stops the run and records nothing.
- A run that has the inputs `seed` and `seed_paths` and the lines is refused: give one of them. A typed message is not read.

## Question kind line

An `rcf-analyze` request asks a protocol question unless it says otherwise. One line in the run's message or the issue body sets the kind:

```text
Question kind: ui-workflow
```

- The values are `protocol` (the same as no line) and `ui-workflow` ([UI-workflow questions](analyze.md#ui-workflow-questions)). A value may stand in backticks.
- The label's case does not matter, and spaces or tabs before it are allowed. A line in a code block counts too.
- A repeated line or another value refuses the request (`kind_line_invalid`): a line that is read wrongly must not pass as no line.
- The request gate records the kind in the run's `request.json`; every gate of the run reads it there. The node's output has it as `kind`.

## Triage with factory:triage

The diagram shows how the label `factory:triage` leads to a workflow or to the owner.

```mermaid
flowchart TD
  label["owner adds the label factory:triage"] --> request["request: intake gate"]
  request --> routes["routes: what the policy allows"]
  routes --> classify["classify: read-only agent proposes"]
  classify --> route["route gate decides"]
  classify -->|"failed"| failed["classify-failed, issue-unclassified: owner comment classifier_failed, run fails"]
  route -->|"every route"| comment["issue-triaged: one comment on the issue"]
  route -->|"deliver"| b1["run-ended binding deliver-after-triage"]
  route -->|"bench"| b2["run-ended binding bench-after-triage"]
  route -->|"analyze"| b3["run-ended binding analyze-after-triage"]
  route -->|"owner"| owner["owner: starts nothing. Reasons include protected_path, paths_unreadable, no_policy_for_route, policy codes, unclear"]
  b1 --> deliver["rcf-deliver"]
  b2 --> bench["rcf-bench"]
  b3 --> analyze["rcf-analyze"]
```

In a repository that registers the delivery pack's bindings ([Setup](#setup)), `factory:triage` is the one label for any work: the owner adds it, and `rcf-triage` routes the issue. `factory:deliver`, `factory:bench` and `factory:analyze` stay as direct entry points in every repository that registers their bindings.

The run has seven nodes:

1. `request`: the intake gate above, with the label `factory:triage` and the same refusals. A triage run needs an issue; without one it fails with `issue_invalid`.
2. `routes`: reads the policy (the descriptor `.archon/factory.json` merged over its profile, or the old `.archon/radio-cps-factory.json`, on the target branch, fetched from `target_remote` as `rcf-deliver` does; the checkout's copy only names the target) and lists the routes it allows. Each route uses the policy loader of its own workflow, so a route is allowed only when that workflow's preflight would accept the policy:

   | Route | The policy has |
   | --- | --- |
   | `deliver` | the delivery keys (`schema_version`, `checks`, `qa_allowed_executables`), valid as `rcf-deliver` reads them |
   | `bench` | a valid `bench` key |
   | `analyze` | a valid `analyze` key |

   A policy that cannot be read allows no route; the route gate sends the issue to the owner with the policy's code.
3. `classify`: an agent with read-only tools (Read, Grep, Glob), project settings only and no network. It gets the request and the allowed routes, and returns `route` and `reason` from fixed enums, and `affected_paths`: the paths the issue names and the paths the change would touch, at most 50, each relative to the repository root. Nothing else.
4. `route`: the route gate (`.shared/triage.py`). It decides; the agent only proposes.
   - A policy that cannot be read becomes `owner` with its code, whatever the agent proposed.
   - An answer that does not parse becomes `owner` with `unclear`: not an object, other fields, or a reason code that does not belong to the route.
   - A route the policy does not allow becomes `owner` with `no_policy_for_route`.
   - For `deliver`, `bench` and `analyze`, the gate then reads the paths.
     - A proposed path that is not a plain relative path or glob (`/` separators, no leading `/`, no empty, `.` or `..` part), or a policy whose `protected_paths` is not a list of strings, becomes `owner` with `paths_unreadable`.
     - A path that overlaps a pattern of the policy's `protected_paths` becomes `owner` with `protected_path`; the gate uses the same glob matcher as `rcf-deliver`'s specification check.
     - Fail closed: what the gate cannot read goes to the owner.
   - Otherwise the route stays.

   Its `route` is the run's outcome (`returns: { node: route, outcome: route, summary: reason }`).
5. `issue-triaged`: one comment on the issue (see below).
6. `classify-failed`: a gate that reads from Archon's node outcomes whether `classify` failed. Archon passes no output of a failed node on, so `route` and `issue-triaged` do not run then. It runs when `routes` completed (`trigger_rule: one_success`), so not after a refused intake.
7. `issue-unclassified`: only when `classify` failed. The owner comment with `classifier_failed` (see below).

### Reason codes

`.shared/triage.py` holds the one table of texts. The comment holds the text of the code, never the agent's words.

| Code | Route | Text |
| --- | --- | --- |
| `clear_change` | `deliver` | The issue describes a change to the software that the delivery workflow can build. |
| `needs_capture` | `bench` | The issue needs new captures or measurements on the bench. |
| `needs_analysis` | `analyze` | The issue asks a question that analysis of the vendor material answers. |
| `unclear` | `owner` | Triage could not tell which workflow the issue needs. |
| `several_workflows` | `owner` | The issue needs more than one workflow. Split it into one issue per workflow. |
| `not_factory_work` | `owner` | The issue is not work for the factory. |
| `no_policy_for_route` | `owner` | The policy of this repository does not allow the workflow that the issue needs. |
| `protected_path` | `owner` | The change would touch a protected path of this repository, which only the owner may change. |
| `paths_unreadable` | `owner` | Triage could not read which paths the change would touch, or the protected paths of the policy. |
| `policy_unreadable` | `owner` | Triage could not read the policy of this repository on its target branch. |
| `policy_missing` | `owner` | The target branch of this repository has no policy: neither the descriptor nor the old policy file. |
| `policy_two_sources` | `owner` | The target branch of this repository has both the descriptor and the old policy file. Keep one. |
| `descriptor_invalid` | `owner` | The policy on the target branch of this repository is not valid. |
| `profile_unknown` | `owner` | The descriptor on the target branch of this repository names a profile that this pack cannot use. |
| `descriptor_leak` | `owner` | The policy on the target branch of this repository holds text that the leak filter withholds. |
| `descriptor_unscannable` | `owner` | The leak filter could not scan the policy on the target branch of this repository. |
| `classifier_failed` | `owner` | The triage agent returned no valid answer. |

The agent may return the first six. Only the route gate returns `no_policy_for_route`, `protected_path`, `paths_unreadable`, `policy_unreadable`, `policy_missing`, `policy_two_sources`, `descriptor_invalid`, `profile_unknown`, `descriptor_leak` and `descriptor_unscannable`; only the comment after a failed classifier carries `classifier_failed`.

### Routing after triage

- `.pack/pack.yaml` declares three run-ended bindings: `rcf-triage` ending with `deliver` starts `rcf-deliver`, `bench` starts `rcf-bench` and `analyze` starts `rcf-analyze` (Archon docs: *Workflow Language, Pack bindings* and *Workflow Triggers, Start a stage when a run on an item ends*).
- Each starts on the same item (`issue-<n>`) and passes `issue: { input: issue }`, the triage run's own input.
- The started run reads the issue again in its own intake gate.
- It accepts `factory:triage` in place of its own label, with the same history checks against the add event of that label.
- When both labels are on the issue, the workflow's own label counts.
- The started run keeps every owner approval of its workflow.

`owner` starts nothing. Archon lists the item as `stopped` in `archon workflow attention`, with the reason code as the summary. `archon validate workflows rcf-triage` warns about this on purpose. The owner then adds one of the direct start labels, or edits the issue and removes and adds `factory:triage` again: the new add event is the new approval.

A classifier that returns no schema-valid answer fails its node, and Archon fails the run: the run has no outcome and starts nothing. `issue-unclassified` posts the owner comment with `classifier_failed`; a failed comment does not change how the run ends. The gate's `unclear` rule covers an answer that reaches it but does not parse.

### Comment

```text
deliver, bench, analyze:  rcf-triage run <id> routed this issue to rcf-<route>.

                          Reason: <text of the code>

                          rcf-<route> starts next.
owner:                    rcf-triage run <id> needs an owner decision for this issue.

                          Reason: <text of the code>

                          Next step: add factory:deliver, factory:bench or factory:analyze, or edit the issue, then remove and add factory:triage.
```

The comment gate (`issue_comment`, event `triaged`) takes the route and the reason from the route gate's output, or `owner` and `classifier_failed` after a failed classifier, and refuses any other value. A gate's own code goes only with `owner`. A failed comment never fails the run.

### Setup

Run the setup above. `archon pack bindings` writes the label binding `triage-from-label` and the three run-ended bindings `deliver-after-triage`, `bench-after-triage` and `analyze-after-triage` beside the `factory:*` bindings. Register all of them in every repository. `rcf-triage` routes only to the workflows the repository's policy allows.

- A label that is already on an issue when a binding first observes the repository starts nothing. Remove and add the label again to start the run.

## The delivery PR closes the issue

A delivery run from an issue records the issue number in its run state when the request node passes. `publish` writes one line, `Fixes #<n>`, at the end of the PR body, from that record only. The number is the one the gate read from the tracker; no agent text feeds it. A run without an issue has no such line. Merging the PR closes the issue on GitHub; the pack does not close it.

## Comments on the issue

A run that started from an issue (`source` is `issue`) posts fixed comments on that issue. A run without an issue posts nothing and does not call `gh`.

| Event | When | Workflow nodes |
| --- | --- | --- |
| `started` | after the request node passed; in `rcf-deliver`, after the baseline too | `issue-start` (all three) |
| `waiting` | before each owner approval wait | `issue-spec-ask`, `issue-path-ask`, `issue-radio-ask` (deliver); `issue-ask` (bench, analyze); `review-ask` (analyze) |
| `ended` | after `result`, before the node that stops; `publish` does not wait for it | `issue-end` (all three); `issue-spec-stopped` (deliver, a specification that did not pass); `issue-failed` (all three, a run in which a node failed) |
| `triaged` | after the route gate of `rcf-triage` | `issue-triaged` (triage only; see Triage with factory:triage) |

The text is a fixed template per event. `<w>` is `deliver`, `bench` or `analyze`, and `<id>` is the run ID.

```text
started:  rcf-<w> run <id> started for this issue.
waiting:  rcf-<w> run <id> waits for an owner decision.

          Approve: <how to approve>
          Reject with text: <how to reject with the text "what to change">
          Reject without text: <how to reject>

          At an rcf-deliver specification review, a reject with text reworks the specification
          and a reject without text stops the run. What approve and reject do at this wait is in
          `archon workflow attention <id>`.
ended:    rcf-<w> run <id> ended: <status>[, result <STATUS>[, reason <code>[, <code>...]][, open questions <n>]].
failed:   rcf-<w> run <id> ended: failed, node <node>[, failing checks <id>, <id>..., base commit <sha>].

          <fixed advice: resume or start again; for a failed baseline, the three ways on>
```

- `<how to approve>` and the two reject lines follow the machine's mode ([Continue a run](setup.md#continue-a-run)). They answer the wait by its ref, which the comment writes as `<ref>`: `archon workflow attention <id>` lists it. In token mode they are the commands `` `archon workflow answer --ref <ref> --choose approve` ``, `` `archon workflow answer --ref <ref> --choose reject --text "what to change"` `` and `` `archon workflow answer --ref <ref> --choose reject` ``. In App mode they name the Console of `archon serve`, or `` `POST /api/attention/answer` `` on that server with the JSON body `` `{"ref": "<ref>", "choose": ["approve"]}` `` (or `["reject"]`, with `"text": "what to change"` for the reject with text), because a run that the CLI continues has no credential source. `what to change` is a fixed placeholder for the owner's own words.
- The note on the two rejects is the same for every wait. What a reject does at the other waits (the path review, a radio session, a bench batch, an analysis batch or review) is in the wait's own attention text.
- `<status>` is `completed` when the gate's own verdict is yes (`result` says `ok` for bench and analyze, `ready` for deliver) and `stopped` in every other case.
- The comment never holds agent text, a plan, an artifact, a file path, a reason sentence or the text of the issue ([Full specification](#full-specification) is the one comment that does). The only path in it is the server's API path in App mode.
- The fields are the workflow name, the run ID, the event, the status word and, for `ended`, the gate's status word, its reason codes and the number of open questions.
- The wait comment carries no attention text: the owner finds in Archon what waits: the batch, the specification or the [review findings](analyze.md#review).

`<STATUS>` and the codes after it come from the `result` gate of the run. Each must be in the gate's own allow-list, which the comment gate checks again when it writes the comment; anything else is dropped. A status outside the list drops the whole `, result ...` part, and the comment reads `ended: <status>.`

- `rcf-analyze`: `<STATUS>` is `PREFLIGHT`, `COMMITTED`, `OPEN`, `UNCONFIRMED`, `REFUSED`, `INCOMPLETE` or `LOCKED` (`analyze_gates.END_STATUSES`).
  - For `REFUSED` the reasons are the codes of the result check's rules (`review`, `empty`, `scope`, `test`, `facts`, `notes`, `generated`, `new_id`; see [analyze.md](analyze.md)) and the leak filter's codes (`analyze_gates.REFUSED_CODES`).
  - For `UNCONFIRMED` they are the failing check ids: ids of the checkout policy's `analyze.checks`, and `coverage`.
  - A failed commit leaves `UNCONFIRMED` without a reason.
  - For `OPEN`, `open questions <n>` gives the number of open questions.
- `rcf-bench`: `<STATUS>` is the status of `result`: `DONE`, `STOPPED`, `REJECTED`, `INCOMPLETE`, `FAILED`, `EXPIRED` or `UNANALYSED` (`bench_gates.END_STATUSES`). No reason codes.
- `rcf-deliver`: `issue-end` posts the result gate's verdict word (`READY` for a ready candidate, otherwise `ESCALATED`), `issue-spec-stopped` the specification's stop word (`REJECTED` or `STOPPED`) (`rcf.END_STATUSES`). No reason codes.

- A run in which a node failed (all three workflows, one gate action `issue_failed` in `.shared/rcf.py`): `issue-failed` posts the `failed` comment instead of `issue-end`, which needs the output of `result`, and `result` fails with the run. It runs after `result` also when it failed and binds no node output; it reads Archon's node outcomes; `rcf-deliver` also reads the run state and the baseline record.
  - In `rcf-deliver` the issue is the one `request` recorded; `rcf-bench` and `rcf-analyze` use the run's input `issue` whether `request` completed, failed or never ran, because their `request` takes exactly that issue; it is the node's only `with:` value. In `rcf-deliver` a failed `request` recorded no issue and posts nothing. The gate accepts a positive whole number; any other value, or no input, posts nothing (`not_from_issue`). The comment is the same fixed words. For `preflight` the advice is to start the run again, after fixing the problem that `archon workflow attention` names. A run that failed before `init` has no policy, so the leak filter has no terms and only the fixed words are posted; so does a project of `rcf-bench` or `rcf-analyze` whose policy file is absent or cannot be read (invalid, or a wrong shape, such as a policy with no `bench` or `analyze` key). A deny term found in the comment withholds it (`comment_withheld`); in `rcf-deliver` an unreadable policy withholds the check ids and the commit. An `rcf-analyze` run from an issue that ends at preflight (its result status `PREFLIGHT`, no node failed, `request` never ran) is commented by `issue-end` on the run's input issue, with the usual ended words. `rcf-bench` and `rcf-analyze` read the filter's terms from the project's policy (descriptor or old file) and have no baseline, so they post the node id and the resume or start-again advice only; a bench or analysis preflight problem, a lock or a VM start failure is named by `archon workflow attention`, never in the comment.
  - The comment holds the failed node's id and fixed advice: resume the run (in the machine's mode, as for `waiting`), or start it again when no node completed (for `rcf-deliver`, as `result`'s own error says; the `result` of `rcf-bench` and `rcf-analyze` always says resume). For a failed `baseline` it also holds the failing check ids and the base commit, and the three ways on: repair the base, name the checks in the issue's `Baseline failing:` line, or start the run with `baseline: continue`.
  - It never holds error text, log text or a file path. A check id is posted only when it is a check of the policy or an oracle, the commit only when it is a full commit hash.
  - The outbound leak filter scans the text. When it finds something in the check ids or the commit, they are withheld whole and the comment says so. More than 20 failing checks, or an id over 64 characters, are not listed (the comment says so and keeps the base commit); when it still finds something, nothing is posted (`comment_withheld`).
  - A run stopped only by a provider usage limit posts nothing (`provider_limit`): Archon resumes it. A run that ends normally posts nothing here (`not_failed`): `issue-end` posts.

For deliver, `completed` means the candidate is ready. `publish` runs beside the comment, not after it, so a comment never blocks the PR. A later publish failure is not posted; the run fails in Archon.

- The gate (`issue_comment`, `.shared/intake.py`) runs `gh issue comment <n> --body-file -` in the run's checkout, with the body on standard input.
- `gh` therefore writes to the target's own repository, with the automation account's token when the machine sets one.
- A failed comment never fails or blocks the run.
- The node's output then reads `posted: false` with the reason `issue_comment_failed`, and the run goes on.
- A run without an issue reads `not_from_issue`.

### Full specification

The one comment that is not a fixed template. At an `rcf-deliver` specification review of a product project, the specification gate posts the full specification (`00-specification.md`, with the requirement table) as one comment, under a fixed line with the run ID, the round and the spec digest, and links it from the ask ([Ask format](architecture.md#ask-format)).

- The outbound leak filter scans the whole comment with the run's deny terms, allow list and literals. A finding withholds it whole (`comment_withheld`); nothing is redacted. The run state records the reason codes, never the text, and the ask names them and the run artifact instead.
- An oracle project and a project with an old policy file get no such comment.
- It goes through the same `gh issue comment` call as the fixed comments.

### Ends that cannot post

- A run that the owner or the engine cancels or abandons while a node runs. No node runs after it.
- A `rcf-deliver` run that fails in `request` (the intake refused the issue): no issue is known, and no refusal comment is posted. The refusal is in the run's error. `rcf-bench` and `rcf-analyze` comment on their input `issue` in that case.
- A run in which `result` itself fails: `issue-end` needs its output. All three workflows post through `issue-failed`.
- A run stopped only by a provider usage limit: Archon resumes it, so no comment.
- The delivery run's `spec-stopped` end posts through `issue-spec-stopped`; its other `cancel` end (`escalated-stop`) follows `issue-end`, so it posts. The bench and analyze `stopped` ends follow `issue-end` too.

The time waits of the bench queue and of the VM job (`queue-pause`, `vm-pause`) are not owner decisions and post nothing.

## What stays in Archon

- Every approval and the run's end.
- The run belongs to the item `issue-<number>`; `overlap: queue` lines up several labels on one issue.

## Open points

- `gh` reads the repository from the checkout's remote. A fork checkout may read the wrong repository.
- A delivery from an issue does not stack on the open PR stack; it builds on `target_branch`. Its PR base is another branch only when `target_ref` names one. Such a PR carries the `Fixes` line too, but GitHub closes an issue only when the PR merges into the default branch.

## See also

- [Issue labels](labels.md)
- [Deliver a change](deliver.md)
- [Bench](bench.md)
- [Analysis](analyze.md)
- [Setup](setup.md)
- [Project policy: triage](policy.md#triage)
- [Glossary](glossary.md)
