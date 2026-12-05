# Issue intake: start a run from a label

A label on an issue of the target repository starts `rcf-deliver`, `rcf-bench` or `rcf-analyze`. The label only starts the run. Every approval stays in Archon: the specification review, the path review and the radio session of a delivery, the bench batch approval and the analysis bench sessions. A run that started from an issue comments on that issue at fixed points (see Comments on the issue).

## What the pack gives

| Workflow | Label | Input |
| --- | --- | --- |
| `rcf-deliver` | `factory:deliver` | `issue` (optional) |
| `rcf-bench` | `factory:bench` | `issue` (optional) |
| `rcf-analyze` | `factory:analyze` | `issue` (optional) |

- `.pack/pack.yaml` declares one recommended binding per workflow: `label.changed`, action `added`, `subject.kind` `issue`, `label.name` the label, input `issue` from `subject.number`, item `issue-<number>`, `overlap: queue`. It starts nothing. Archon 0.18 reads it with `archon pack bindings` (Archon docs: *Workflow Language, Pack bindings* and *CLI, pack bindings*).
- The binding names the workflow by its YAML name. The entrypoints of `archon-plugin.json` carry the same names, because `archon pack bindings` and `archon validate` refuse a binding for a workflow that no entrypoint lists.
- The `.shared/intake.py` gate (node `request`, after the read denials and before the first agent) turns the input into the request.

## Setup for a target repository

1. Create the labels `factory:deliver`, `factory:bench` and `factory:analyze` in the repository.
2. Write the binding files for the repository. Give the logins that may start work by labelling:

   ```sh
   archon pack bindings radio-cps-factory --repo github.com/<owner>/<name> --labellers <login>,<login>
   ```

   The command adds `label.actor.login` to each binding. A label that anyone else adds starts nothing. This is the only check of who added the label; the gate does not repeat it.
3. Register each written file as the command prints. Without a webhook, `archon tracker sync` observes the label, and `archon trigger schedule install` runs it on a timer.
4. Run `archon trigger check`.

Without `issue`, the workflows behave as before: the run's message is the request.

## Breaking change: entrypoint names

The keys under `entrypoints` in `archon-plugin.json` changed from `deliver`, `oracle`, `bench` and `analyze` to `rcf-deliver`, `rcf-oracle`, `rcf-bench` and `rcf-analyze`. Archon 0.18 accepts a pack binding only for a workflow whose YAML name is an entrypoint key. An installed pack runs as `owner/plugin:<entrypoint key>`, so `oe1ebg/radio-cps-factory:deliver` is now `oe1ebg/radio-cps-factory:rcf-deliver`, and the same for the other three. A linked or project copy runs under the YAML name and does not change.

## What the gate checks

With `issue` set, the gate runs `gh issue view <n> --json number,title,body,state,labels,url` in the run's checkout. It fails the run with a reason code when:

| Code | Cause |
| --- | --- |
| `issue_invalid` | `issue` is not a positive whole number (no gh call) |
| `issue_unreadable` | `gh` fails, its answer is not valid, or it answers for another issue |
| `issue_not_open` | the issue state is not `OPEN` |
| `label_missing` | the workflow's label is not on the issue now |
| `issue_empty` | the title or the body is empty |
| `issue_too_long` | the title is over 300 or the body over 20000 characters |
| `label_event_missing` | the issue's timeline has no event that added the workflow's label (also when more than 100 label and rename events newer than it exist) |
| `issue_edited_after_label` | the body was last edited at or after the time the label was last added |
| `issue_renamed_after_label` | the title was changed at or after the time the label was last added |

### Why the history is checked

A stranger can open an issue, the owner reads it and adds the label, and the author can then edit the body. The label approves the text as it was when the owner added it. After the checks above, the gate makes one read-only `gh api graphql` call for the issue's `lastEditedAt` (body edits) and its `LABELED_EVENT` and `RENAMED_TITLE_EVENT` items. It takes the newest event that added the workflow's own label as the approval, and refuses when the body or the title changed at or after it. A tie is a refusal, because the order is then unknown. A malformed answer is `issue_unreadable`; the gate fails closed on doubt. The node's output records the approval as `label_actor` (the login that added the label) and `labeled_at`, and both are empty without an issue. The edit check cannot see a change made after the gate has read the issue; the window is the time between the two calls.

The message holds the code and a fixed sentence, never text of the issue.

The request is `# <title>`, a blank line, and the body. The node `request` returns it in `request`, with `issue` and `source` (`message` or `issue`). The prompts of the agents read `$request.output.request`. They never read `$ARGUMENTS` or the tracker. In `rcf-deliver` the node `request` runs after the baseline and before the oracle questions (the first agent). Every other node follows from there.

The label may be removed after the start and before the gate runs; the run then fails with `label_missing`. A resumed run does not read the issue again, because Archon keeps the completed node.

## The delivery PR closes the issue

A delivery run from an issue records the issue number in its run state when the request node passes. `publish` writes one line, `Fixes #<n>`, at the end of the PR body, from that record only. The number is the one the gate read from the tracker; no agent text feeds it. A run without an issue has no such line. Merging the PR closes the issue on GitHub; the pack does not close it.

## Comments on the issue

A run that started from an issue (`source` is `issue`) posts fixed comments on that issue. A run without an issue posts nothing and does not call `gh`.

| Event | When | Workflow nodes |
| --- | --- | --- |
| `started` | after the request node passed | `issue-start` (all three) |
| `waiting` | before each owner approval wait | `issue-spec-ask`, `issue-path-ask`, `issue-radio-ask` (deliver); `issue-ask` (bench, analyze) |
| `ended` | after `result`, before the node that stops; `publish` does not wait for it | `issue-end` (all three); `issue-spec-stopped` (deliver, a specification that did not pass) |

The text is a fixed template per event. `<w>` is `deliver`, `bench` or `analyze`, and `<id>` is the run ID.

```text
started:  rcf-<w> run <id> started for this issue.
waiting:  rcf-<w> run <id> waits for an owner decision.

          Approve: `archon workflow approve <id>`
          Reject: `archon workflow reject <id>`
ended:    rcf-<w> run <id> ended: <status>.
```

`<status>` is `completed` when the gate's own verdict is yes (`result` says `ok` for bench and analyze, `ready` for deliver) and `stopped` in every other case. The comment never holds agent text, a plan, an artifact, a path, a reason or the text of the issue. The fields are the workflow name, the run ID, the event and the status word. The wait comment carries no attention text: the owner finds the batch or the specification in Archon.

For deliver, `completed` means the candidate is ready. `publish` runs beside the comment, not after it, so a comment never blocks the PR. A later publish failure is not posted; the run fails in Archon.

The gate (`issue_comment`, `.shared/intake.py`) runs `gh issue comment <n> --body-file -` in the run's checkout, with the body on standard input. `gh` therefore writes to the target's own repository, with the automation account's token when the machine sets one. A failed comment never fails or blocks the run. The node's output then reads `posted: false` with the reason `issue_comment_failed`, and the run goes on. A run without an issue reads `not_from_issue`.

### Ends that cannot post

- A run that the owner or the engine cancels or abandons while a node runs. No node runs after it.
- A run that fails in `request` (the intake refused the issue): no issue is known, and no refusal comment is posted. The refusal is in the run's error.
- A run in which `result` itself fails: `issue-end` needs its output.
- The delivery run's `spec-stopped` end posts through `issue-spec-stopped`; its other `cancel` end (`escalated-stop`) follows `issue-end`, so it posts. The bench and analyze `stopped` ends follow `issue-end` too.

The time waits of the bench queue and of the VM job (`queue-pause`, `vm-pause`) are not owner decisions and post nothing.

## What stays in Archon

- Who may start a run: the binding's `label.actor.login` predicate.
- Every approval and the run's end.
- The run belongs to the item `issue-<number>`; `overlap: queue` lines up several labels on one issue.

## Open points

- `gh` reads the repository from the checkout's remote. A fork checkout may read the wrong repository.
- A delivery whose PR base is not the target branch (a stacked PR) carries the `Fixes` line too, but GitHub closes an issue only when the PR merges into the default branch.
