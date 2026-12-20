# Profiles

One profile per kind of project. A project names its kind in `.archon/factory.json`; this pack holds what the kind has in common, so a change to a shared rule is one pull request here.

**Contents**

- [Kinds](#kinds)
- [rcf profiles](#rcf-profiles)
- [Software Factory profiles](#software-factory-profiles)
- [Who may order, answer and merge](#who-may-order-answer-and-merge)
  - [Merge queue step](#merge-queue-step)
  - [Upstream request: merge-queue mode](#upstream-request-merge-queue-mode)
- [Bug items](#bug-items)
- [OpenSpec rules](#openspec-rules)
- [Item titles](#item-titles)
- [Binding script](#binding-script)
- [Status and handoff workflows](#status-and-handoff-workflows)
- [Roll out](#roll-out)

## Kinds

| Kind | Runs on | For |
| --- | --- | --- |
| `oracle` | rcf workflows | a repository that holds a reverse-engineering oracle |
| `product` | rcf workflows | the radio programming software that `rcf-deliver` changes |
| `site` | Archon Software Factory | a website |
| `service` | Archon Software Factory | a running service |
| `pack` | Archon Software Factory | a repository that holds an Archon workflow pack, this one included |

The descriptor's format, the value rules and the merge are in [Descriptor and profiles](policy.md#descriptor-and-profiles).

## rcf profiles

`profiles/<kind>/rcf.json` is a partial [project policy](policy.md#project-policy-archonradio-cps-factoryjson). The descriptor wins key by key. A profile holds a value only when every project of its kind uses it; checks, protected paths and `qa_allowed_executables` differ per project and stay in the descriptor.

| Key | `product` | `oracle` |
| --- | --- | --- |
| `publication` | `pull-request` | `pull-request` |
| `target_remote`, `target_branch` | `origin`, `main` | `origin`, `main` |
| `allow_device_access` | `false` | `false` |
| `max_rounds` | 4 | 4 |
| `min_free_gb`, `max_worktrees` | 30, 30 | 30, 30 |
| `stack` | `true` | |
| `spec_file` | `SPEC.md` | |
| `ci_checks` | | `false` |

No profile sets `spec_files`. A project that sets it in its descriptor replaces the profile's `spec_file`.

`analyze.publication_ready` (default `false`) is a per-project key: no profile sets it, so a project's descriptor switches it on.

A run reads the profile from the pack copy it froze, the descriptor from the target branch, and records the digest of both and of the merged policy.

## Software Factory profiles

`profiles/<kind>/factory/` holds `settings.json` and the policy documents `policy/{triage,build,tests,review,land,discoveries,rulings}.md`. The documents are plain text for the Software Factory's agents. They name no project and no person. `settings.json` sets `land_gate` to `policy` for every kind.

- **Protected paths** are generic per kind and listed in `land.md`: `.archon/**`, `.github/**`, `AGENTS.md` and `.archon/factory.json` for every kind; `pack` adds `.shared/**`, `.pack/**`, `archon-plugin.json`, `tools/ci.sh`, `rcf-land-queue/**` (the merge queue step's workflow; its rules are in `.shared/land_queue.py`) and `profiles/**` (the land policies and settings of every kind, this list included); `site` adds container and deployment files; `service` adds lock files.
- **Required checks** are what the branch rules of the project require. The documents name no check.
- A descriptor of one of these kinds takes only `validate_command`, `in_work_label`, `member_issues`, `land_gate`, `shadows`, `drain`, `drain_size`, `merge_queue` and `short_name`. The first seven override the profile's settings. `merge_queue` (`true` or `false`, default `false`) is no Software Factory setting: it says whether the [binding script](#binding-script) binds the [merge queue step](#merge-queue-step). Nor is `short_name`: it names the project in [item titles](#item-titles).
- **Discoveries.** `discoveries.md`, the same text for every kind, says which faults the Software Factory files as items after a change landed: only severe ones. The run's result names what it dropped.
- The policy documents of `service` and `pack` cite [OpenSpec rules](#openspec-rules) for a repository that has `openspec/` at its root.
- The agents read the documents from outside the checkout, as absolute paths of the installed pack, passed as binding inputs (`triage_policy`, `build_policy`, `test_policy`, `review_policy`, `land_policy`, `discoveries_policy`). A binding input overrides the project's settings file, so the project needs none. The Software Factory reads `rulings.md` from beside the policy documents.

## Who may order, answer and merge

- **Order.** Anyone with write access to the repository: the `request` gate of the rcf workflows checks the permission of the account that added the label ([Who may start a run](intake.md#who-may-start-a-run)). The Software Factory's label bindings have no actor list. Both count the label of an account that can label.
- **Answer.** An rcf run waits for the owner's approval on the host: through `archon serve` in App mode, `archon workflow answer` in token mode ([Continue a run](setup.md#continue-a-run)); a Software Factory ask is answered in Archon on the host.
- **Merge.** With `land_gate: policy`, a maintainer's approving review is the decision to merge. The Software Factory's land stage merges a change only when the pull request has an approving review from an account with write access at its current head and no review that requests changes, every check the branch rules require is green, and it touches no protected path. It merges with a method the branch rules allow, as the automation identity, never with force. Otherwise it asks. Where the branch rules require the merge queue, the [merge queue step](#merge-queue-step) puts the change into the queue instead. No rcf workflow merges.
- **Operator check.** An organization's triage role can add labels without write access. Do not grant it to anyone who should not order work: the rcf gate refuses that person's label, and a Software Factory label binding would start from it.

### Merge queue step

The forge's merge is a direct merge. Where the branch rules of `main` require the merge queue, as in this repository, GitHub refuses it (`pr.merge`, HTTP 405), and the land stage asks. Until the forge can use the merge queue, the delivery pack's workflow `rcf-land-queue`, run by `archon serve` as the factory's GitHub App, puts an allowed factory pull request into the queue. A queue entry made as the App starts the `merge_group` checks; one made with a GitHub Actions `GITHUB_TOKEN` does not. Its setup is in [Merge queue step (pack repositories)](setup.md#merge-queue-step-pack-repositories).

- **Where.** Only in a Software Factory repository whose descriptor has `"merge_queue": true` and whose merged settings have `land_gate: policy`. The [binding script](#binding-script) installs one run-ended trigger there, with the repository, the App's bot login and the descriptor's profile as launch inputs, and nowhere else. A binding in `.pack/pack.yaml` cannot name another pack's workflow, so the script writes the trigger itself.
- **When.** When the Software Factory's land run on the repository ends `stop`. GitHub's 405 refusal of the direct merge ends it so. The trigger takes the pull request from the land result's `change` (its URL); the step accepts it only as a pull request of the trigger's repository. Any other `stop` of the land run starts the step too; it then only checks its own rules. The trigger's resource has capacity 1: one run per repository at a time, so a run reads what the runs before it left. It reads the pull request, its reviews, its files, each approver's permission, its queue entry and the checks at its head from GitHub, not from the land result. The run observes the land run's item: it never stops, ends or moves it.
- **What it checks.** The rules of the land policy: the author is the factory's GitHub App, a person with write access approved the current head, no reviewer's latest review requests changes, and no changed file (or old name of a renamed file) matches a protected path. Only an approval from an account of type `User` counts; a bot's, the App's included, neither counts nor stops the run. The pull request must be open, not a draft, and based on the default branch. It reads the protected paths from the `Protected paths:` line of `profiles/<profile>/factory/policy/land.md` in the pack copy the run froze, never from the pull request or the checkout. That line is their only copy, and it holds the step's own files (`.shared/**`, `.pack/**`, `rcf-land-queue/**`) and the policy itself (`profiles/**`), so a change to the step or to its policy never lands through it. It refuses when it cannot read the policy or the whole file list.
- **What it does.** When the rules hold, it reads everything again. When they still hold and the pull request is not in the queue yet, it looks at the checks at the head: while any check is pending or red it waits (`waiting`) and changes nothing. Nothing runs it again when the checks settle: answer `land` on the land stage's ask once they are green. The land run stops again and starts the step again. When they are green, it adds the pull request to the merge queue with `enqueuePullRequest`, pinned to the head it checked (`expectedHeadOid`). The merge queue then tests the change against the latest default branch and merges it with its own method. Never past the branch rules.
- **Over time.** It runs only after a land run stops. When a rule fails then, for example after a review that requests changes or a dismissed approval, it takes the pull request out of the queue (`dequeuePullRequest`). GitHub itself drops a queue entry whose head moved or whose checks fail. The Software Factory opens its pull requests as drafts, so a land run on a draft is refused (`pr_not_open`).
- **Only what it could have queued.** It queues and dequeues only a pull request that the App authored and that touches no protected path. It never touches another pull request: one that a person queued by hand, such as a factory pull request that touches a protected path, stays as that person left it. Without an App login it refuses everything and changes nothing (`app_login_unset`).
- **Where to look.** The output of the run's `sync` node in Archon: `action` (`queued` when it added the pull request at its head, `in_queue` when it is in the queue already, `waiting` while the checks at the head are pending or red, `dequeued`, or `refused` when there was nothing to change) and the reason codes (`app_login_unset`, `author_not_app`, `pr_not_open`, `changes_requested`, `no_approval_at_head`, `approver_without_write`, `protected_path`, `policy_unreadable`, `files_unreadable`, and with `waiting` `checks_pending` or `checks_red`). It never names files or quotes reviews. A refusal shows nowhere on the pull request. A gh error fails the run.
- **Limits.**
  - It checks the approval rule a second time, beside the land stage's agent. It does not see the land stage's hold after a red landing branch, its combined-tree check, unchecked commits or rulings.
  - Any red check at the head blocks the enqueue, not only the checks the branch rules require.
  - A change request or a dismissed approval after the pull request was queued is seen only on the step's next run, after the next land run that stops. Until then the queue can merge it.
  - The land stage still tries its direct merge and ends in its ask. That ask has no verified answer for a change the queue already merged:
    - Do not answer `drop` or `reshape`. Both run the Software Factory's close stage, which writes a public "closed without merging" comment on the pull request and then asks the forge to close it. By a reading of the close stage and the forge plugin, not a run: the forge refuses to close a merged pull request, and the item then stops for attention with an instruction to close the change by hand.
    - A candidate, not yet verified: record the merge on the item with `archon item merge-record --project <owner>/<name> --item <key> --change <pull request URL> --at <ISO time> --commit <merge commit>`.
    - Not yet known: what `land` does on a pull request that is already merged, and whether `item merge-record` takes the item to `landed` and starts the after-merge check. The live check of this step answers both ([setup](setup.md#merge-queue-step-pack-repositories)). Until then, leave the ask open and check the `ci` run of the push to `main` yourself.
- **End.** Remove `rcf-land-queue`, `.shared/land_queue.py`, the land-queue trigger in `tools/factory_bindings.py` and the `merge_queue` key when the forge's land merge step can use the merge queue.

### Upstream request: merge-queue mode

Text to file with the forge plugin:

> **`pr.merge` cannot land a change where the branch requires a merge queue.** When the branch rules of the base branch require the merge queue, `forge pr.merge` gets HTTP 405 and the Software Factory's land stage stops with an ask, although its land policy allows the change.
>
> **Ask.** A merge-queue mode in `forge pr.merge` or in the land merge step: when the base branch requires the merge queue, enqueue with the `enqueuePullRequest` GraphQL mutation, pinned with `expectedHeadOid` to the head the land gate checked, and report `queued` instead of `merged`. The item reaches `landed` when the queue merges the pull request, and the land stage asks when the queue removes it.
>
> **Why.** The land gate stays the only place that decides, and the item reaches `landed` without a second tool beside the factory that checks the land rules again.

## Bug items

A fix must show that the bug exists. The policy documents of the `pack` profile cite this section and do not restate it. Agents apply it today; a later change adds a CI check that enforces it in code.

- **What a bug is.** An issue with the `bug` label, or an item or pull request whose title type is `fix` (`fix:`, `fix(scope):` or `fix!:`). Nothing else is a bug: `feat` is not. A bug pull request is one whose title type is `fix`, or one that resolves a bug issue (`Fixes #<n>`).
- **What a bug item states.**
  1. What was observed and what was expected.
  2. How often it occurs: a count and a time span.
  3. A reproduction: a test, or a command with its expected output, that fails on the current target branch. A reproduction that passes there counts as missing.
- **Triage.** A bug item that misses any of the three goes to `shape`, and the result names each missing piece. Triage never routes it to build.
- **Build.** The first commit of a bug fix adds only the reproducing test. The fix follows in later commits.
- **Review.** In its scratch worktree, the review runs the new test at the pull request's base commit (the merge base of the head and the base branch) and confirms that it fails, then runs it at the head and confirms that it passes. It states both results. A bug pull request whose test passes at the base is returned. The review runs only that test, not the whole suite.
- **Waiver.** Only the reproduction can be waived, for a bug that no test can show on the target branch, for example a failure seen on one CI platform only. The waiver is a comment on the issue from an account with write access to the repository (the people who may [order](#who-may-order-answer-and-merge)). It names why no test can fail on the target branch and the check that stands in for the test. A waiver in a pull request, in the item text, or from an account without write access does not count. The observed and expected statement and the frequency are still required. For a waived bug, the build makes no test-first commit and its pull request body links the waiver comment; the review makes no base run, states that the waiver applies, and runs the stand-in check where it can.

## OpenSpec rules

Only for a repository that has `openspec/` at its root. A repository without it is judged as before. A capability spec is a file `openspec/specs/<capability>/spec.md`. A scenario is a `#### Scenario:` block in one. The policy documents of the `service` and `pack` profiles cite this section and do not restate it. The rcf prompts quote, word for word, the rules they apply (`tests/test_rcf_contracts.py` checks this). A finding names its rule by the rule's bold name.

1. **Broken scenario.** A change after which a scenario in `openspec/specs/` no longer holds is a defect.
2. **Behaviour without spec.** A change that adds or alters behaviour and changes neither the capability spec in `openspec/specs/` that describes it nor a spec delta under `openspec/changes/` is a finding.
3. **Scenario without test.** Every scenario that a change adds or modifies has a test that checks it, or the change names it as a manual check.
4. **Area specs.** Triage reads the capability specs in `openspec/specs/` of the area the item touches and cites them.

- **Triage.** Rule 4. When the item alters behaviour that a capability spec describes, the result cites that spec.
- **Build.** Rules 1 to 3 hold before the change is handed over: it updates the spec with the behaviour, keeps every scenario true, and tests each scenario it adds or modifies, or names it as a manual check in the pull request. In rcf-deliver the gate holds rule 2 at every round: no active change is left, and each requirement that declares a change of behaviour changes the spec file that describes it ([OpenSpec change directory](architecture.md#openspec-change-directory)).
- **Tests.** Rules 1 and 3.
- **Review.** Rules 1 to 3. Each finding starts with the rule's name. Findings stay proposals, and the review's existing rules decide what blocks.

## Item titles

Every item that a factory label starts, and every split member filed as an issue, gets a title beside its key, for example `acme-46-analyze-frame-dump-check` beside `issue-46`. Archon stores it with `archon item title-set`, and every read of the item returns it: the Console, `archon workflow items` and `archon workflow runs --item <key>`.

- **Format.** `<project>-<n>-<kind>-<words>`.
  - `project`: the descriptor key `short_name` (1 to 24 lower-case letters and digits; both families take it). Without it, the repository name, lower case, up to its first `_` or `-`.
  - `n`: the number of the issue or pull request; for a split member, the member's own issue.
  - `kind`: the job. `triage`, `analyze`, `deliver` or `bench` for the rcf workflows; `build` (the `factory` label on an issue) or `review` (the `factory-review` label on a pull request) for a Software Factory repository.
  - `words`: at most 3 words of the issue or pull request title, lower case. A conventional-commit prefix (`feat:`, `fix(x):`, `feat!:`) and stop words such as `the`, `of` and `for` are left out. Words are folded to ASCII: `ä`, `ö`, `ü` and `ß` become `ae`, `oe`, `ue` and `ss`, other accents are removed (`é` becomes `e`), and a word with a letter that has no ASCII form is left out whole. A title that leaves no words gives `<project>-<n>-<kind>`.
- **rcf workflows.** The request gate of `rcf-triage`, `rcf-analyze`, `rcf-deliver` and `rcf-bench` sets the title once it has accepted the issue, from the issue title it read. Each run sets it again with its own kind, so the item shows its current job: a triage that routes to delivery turns `-triage-` into `-deliver-`. A run from a typed message, and a run that stops before its request gate, sets none. `rcf-refresh` runs have no item, and an `rcf-land-queue` run only observes the land run's item; neither sets a title.
- **Software Factory repositories.** This pack cannot change the Software Factory pack. Its workflow `rcf-item-title` (one gate node) sets the title in two cases. The [binding script](#binding-script) binds it on every Software Factory repository, with capacity 1 per repository. It reads the title with gh and `short_name` from the checkout's descriptor.
  - **A label.** It runs on the label that starts the Software Factory's work, on the same item (`issue-<n>` for `factory`, `pr-<n>` for `factory-review`).
  - **A split member.** The split files each member as an issue whose first line is `<!-- software-factory:member <member key> -->` (with `member_issues` on), then orders the member on that key (`issue-<parent>-<slug>`), not through a label. So `rcf-item-title` also runs on every new issue (`issue.lifecycle`, `opened`; the polling GitHub source delivers it) on no item of its own. When the issue's first line is the marker, it titles the item that the marker names, with `archon item title-set --item <member key>`, kind `build` and the member issue's own number. Archon creates the item when the order has not reached it yet. Any other new issue sets nothing (`title_not_member`).
  - **Known limits.** A member ordered as text (`member_issues` off, or an issue that could not be filed) and an item that the drain orders get no title. The later stages of the Software Factory keep the title it got at the start. The marker is not checked against its author, so a new issue that copies it can retitle the item it names. An operator can set a title by hand: `archon item title-set --project <owner>/<name> --item <key> --title <title>`.
- **Leak filter.** The title is built only from the target repository's issue title, its name and fixed words. In a repository with an rcf policy the outbound leak filter reads it first; a refused title falls back to `<project>-<n>-<kind>`, and a refused fallback sets nothing. When the policy cannot be read, the title has no words.
- **Never fails a run.** A title that is not set is one line on the run's stderr, `item title: <code>` (`title_fallback`, `title_withheld`, `title_no_run` or `title_failed`), with no title text. `rcf-item-title` also returns the code as its `title` node's output, with `title_not_member` for a new issue that is no split member.

## Binding script

`tools/factory_bindings.py --owner <owner>` plans the bindings of the repositories that carry a descriptor and prints the plan. It registers and retires bindings only with `--apply` (`--dry-run` is the default, spelled out). A plan needs `--run-as <user-id>`: Archon refuses its `--apply --dry-run` call without it, and a plan must not create an Archon user, so without it the tool stops once, before the first repository, and names the option. `archon trigger whoami` prints the id.

- It stops when `archon trigger check` fails, before and after each change. It also stops when a file cannot be written after Archon applied; the message names the file and what Archon did, and the next `--apply` finishes the job.
- A descriptor that names `deny_list_env` variables needs them for the leak filter. The tool takes each one the environment does not set from `<ARCHON_HOME>/.env`, as runs do; the environment wins. A variable that is set nowhere refuses the repository with `descriptor_unscannable`, and the message on stderr names the variable, never a value. An unreadable `.env` stops the tool.
- It lists the owner's repositories that are not archived, and reads `.archon/factory.json` and `.archon/radio-cps-factory.json` from each default branch.
- A repository with both files, or a descriptor that fails the schema or the leak filter, is refused: nothing is bound, and the output line holds reason codes only. A repository with only the old file is left alone until it moves. A project that Archon does not know (`archon project list`) is refused.
- An rcf descriptor (`oracle`, `product`) binds the delivery pack with `archon pack bindings radio-cps-factory --apply`, and the refresh pack where the merged policy has `refresh_prs: true`; otherwise it retires the refresh pack's bindings.
- A Software Factory descriptor gets the delivery pack's three item-title event bindings (the workflow `rcf-item-title`, [Item titles](#item-titles)) and nothing else of that pack's bindings. Archon 0.19 refuses `--apply --only`, and event bindings need no trigger file, so the tool writes these binding files and their source entries itself; it never runs `--apply` for them, and it removes the delivery pack's other binding files and triggers of the repository, except the merge queue step's trigger. Binding files and source entries of the merge queue step's earlier event bindings go the same way on the next `--apply`. An rcf repository never gets them as source entries; Archon's `--apply` writes their files into its bindings folder, where they do nothing.
- A Software Factory descriptor with `"merge_queue": true` and `land_gate: policy` (from the descriptor or the profile) also gets the run-ended trigger of the [merge queue step](#merge-queue-step): `radio-cps-factory-<owner>-<name>-land-queue-after-land` in `<ARCHON_HOME>/triggers`, with the pack provenance of the delivery pack. It starts `rcf-land-queue` when the Software Factory's land run on the repository ends `stop`, with `pr` from the land result's `change` and the launch inputs `repo`, `app_login` (`<slug>[bot]`, from `GITHUB_APP_SLUG`; the environment wins over `<ARCHON_HOME>/.env`) and `profile`. The tool takes the land workflow's name, the trigger host, the run-as user and the checkout from Archon's rendering of the Software Factory pack's land trigger for the repository, and installs the file with `archon trigger add`. When `archon trigger check` reports a problem with it, the tool removes it again; when the rendering has no land trigger, it writes nothing. Both give `land_queue_refused` and exit 1. The trigger needs no source entry. Without the slug the repository's line carries `app_login_unset`, nothing of the step is bound, and the tool exits with 1. When `merge_queue` goes off, `land_gate` is not `policy` or the slug is unset, the trigger is removed with `archon trigger remove` (`land_queue_retired` when something else changed too).
- A Software Factory descriptor binds the Software Factory pack (`--sf-pack`) with the profile's documents as absolute paths under `--pack-dir` (default: `$ARCHON_HOME/workflows/radio-cps-factory`, the link that a release switch keeps current) and the settings in the bindings' launch inputs. A run config cannot carry inputs and every `--apply` writes empty ones, so the tool compares the planned files with the registered ones and applies only when they differ, then writes the inputs into the files it applied. A run that starts in the seconds between the two steps uses the Software Factory's defaults, where `land_gate` is `shadow`: it asks before it merges. Expected, not yet verified: `archon pack bindings --apply` replaces a provenance file with edited launch inputs by one with empty inputs, and the tool then writes the inputs again. Open operator check, to run after the Software Factory pack is installed: bind a disposable project to a Software Factory profile, change its launch inputs and run `--apply` twice. If the Software Factory pack is not installed, the repository is refused with `sf_pack_missing`.
- Event bindings go into the GitHub source plugin's config (`--sources`, default `$ARCHON_WEBHOOK_SOURCES`), which must hold exactly one source with a `bindings` list. The tool keeps `<file>.bak` of the old file. Label intake and CI waits are event bindings, so they work only when the tool knows this file: name it with `--sources <file>` or set `ARCHON_WEBHOOK_SOURCES`, the same file the server reads. Without it, a repository whose pack has event bindings still gets its binding files, but its line carries `sources_not_set` on every run, `unchanged` included, and the tool exits with 1. Run it again with the file to add the event bindings. A run without the file keeps the event-binding ids it recorded before, so a later run with the file still knows its own entries. A retire without the file removes the triggers and binding files, reports `sources_not_set` on every run until a run with the file removes the event entries, and keeps the record of those entries until then.
- A descriptor whose `deny_list_env` names a credential (`GH_TOKEN`, `GITHUB_TOKEN`, or a forge or App setting such as `FACTORY_GH_TOKEN` or `GITHUB_APP_PRIVATE_KEY_PATH`) is refused with `deny_list_credential`; the tool reads no value for it.
- The tool never uses `--force` and changes only what it wrote. A file is the pack's only with the pack's provenance for the repository. A file at a pack path without it is hand-written: Archon refuses it and the repository is refused with `archon_refused`. Whenever Archon refuses a call for a repository, the line reads `archon_refused` and Archon's error text for the repository goes to stderr, never to the JSON lines. The tool records the repository and pack pairs it manages and the event bindings it wrote in the install-scope state document `rcf/factory-bindings`. It adopts a pair whose provenance files already match what the descriptor asks for. An event binding with a wanted id that the tool did not write and that differs refuses the repository with `binding_hand_written`. `--adopt` replaces such an entry, for example one written before the record existed, when Archon's binding file with the pack's provenance for the repository carries the same id; the old file stays in `<file>.bak`. An entry with no such file stays hand-written. With `FACTORY_ORDER_LOGINS` set (the environment wins over `<ARCHON_HOME>/.env`), the tool passes the list to `archon pack bindings --labellers`, so Archon ends every label binding, its binding file and so its source entry, with the predicate `label.actor.login` in that list. The limit applies only to packs with a label binding: Archon refuses `--labellers` for any other pack, so the tool first renders the pack without it and passes it only when the rendering has a label binding. The refresh pack has none and is bound without the limit. An entry that already carries the same limit is then the wanted entry, not hand-written. A different limit, another order of the logins or any other difference still refuses, and with the setting unset an entry with a limit the tool did not write refuses too. A malformed value stops the tool before it changes anything.
- A repository whose descriptor is gone loses the recorded bindings of the three packs: `archon trigger remove` for each trigger file, its recorded event bindings and its binding files. Bindings that are not in the record stay, and the line reads `kept` with `bindings_not_ours`. A failed remove refuses that repository (`archon_refused`, with Archon's error text on stderr), leaves its files in place and lets the other repositories go on.
- A recorded repository that is missing from the listing (archived, past the limit of 1000, or not visible to the token) is reported as `kept` with `repo_not_listed`. `--retire-missing` retires it as above.
- It prints one JSON line per repository: `repo`, `profile`, `action` (`bound`, `unchanged`, `retired`, `kept`, `refused`; `retired` also reports a repository whose only change is a retired refresh pack or merge queue step) and `codes`. It exits with 1 when a repository was refused or a line carries `sources_not_set`, `app_login_unset` or `land_queue_refused`. Without `--apply` nothing changes and the actions `bound` and `retired` read `would_bind` and `would_retire`.

## Status and handoff workflows

Some projects carried workflows that wait for CI, write a verdict, report on the pull request, keep a status comment and label, and mark the pull request ready. The Software Factory does each of these in its own stage, so this pack adds no workflow for them. A pack workflow could not join the Software Factory's stages anyway: a pack binding names only its own pack's workflows.

| Job | Where it is now |
| --- | --- |
| Wait for the checks | the Software Factory's host stage, on the checks the branch rules require |
| Report on the pull request, with a manual test checklist | the Software Factory's report; the checklist is `review.md` |
| Status label on the issue | the `in_work_label` setting |
| Verdict and mark ready | the land stage; with `land_gate: policy` there is no ready step, the approving review decides |
| Commit identity | the branch rules (required signed commits) |
| Browser tests, preview smoke test | the project's CI |

## Roll out

1. Merge this pack and update the live checkout ([Update Archon or the pack](setup.md#update-archon-or-the-pack)).
2. In each project, replace its policy file, workflows and scripts with `.archon/factory.json` and move to the new bindings. A project with an older, different file of the same name must replace it before the update: a project with both files stops with `policy_two_sources`.
3. Run `tools/factory_bindings.py --owner <owner> --run-as <user-id>` to read the plan, then again with `--apply`.
