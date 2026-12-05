# Issue intake: start a run from a label

A label on an issue of the target repository starts `rcf-bench` or `rcf-analyze`. The label only starts the run. Every approval stays in Archon: the bench batch approval and the analysis bench sessions. `rcf-deliver` is not covered yet.

## What the pack gives

| Workflow | Label | Input |
| --- | --- | --- |
| `rcf-bench` | `factory:bench` | `issue` (optional) |
| `rcf-analyze` | `factory:analyze` | `issue` (optional) |

- `.pack/pack.yaml` declares one recommended binding per workflow: `label.changed`, action `added`, `subject.kind` `issue`, `label.name` the label, input `issue` from `subject.number`, item `issue-<number>`, `overlap: queue`. It starts nothing. Archon 0.18 reads it with `archon pack bindings` (Archon docs: *Workflow Language, Pack bindings* and *CLI, pack bindings*).
- The binding names the workflow by its YAML name. The entrypoints of `archon-plugin.json` carry the same names, because `archon pack bindings` and `archon validate` refuse a binding for a workflow that no entrypoint lists.
- The `.shared/intake.py` gate (node `request`, after the read denials and before the first agent) turns the input into the request.

## Setup for a target repository

1. Create the labels `factory:bench` and `factory:analyze` in the repository.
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

The request is `# <title>`, a blank line, and the body. The node `request` returns it in `request`, with `issue` and `source` (`message` or `issue`). The prompts of the agents read `$request.output.request`. They never read `$ARGUMENTS` or the tracker.

The label may be removed after the start and before the gate runs; the run then fails with `label_missing`. A resumed run does not read the issue again, because Archon keeps the completed node.

## What stays in Archon

- Who may start a run: the binding's `label.actor.login` predicate.
- Every approval and the run's end.
- The run belongs to the item `issue-<number>`; `overlap: queue` lines up several labels on one issue.

## Open points

- **Reporting back** is not built. The run does not comment on the issue when it starts, waits or ends.
- `rcf-deliver` has no `issue` input yet.
- `gh` reads the repository from the checkout's remote. A fork checkout may read the wrong repository.
