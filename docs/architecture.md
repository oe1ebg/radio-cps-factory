# Architecture

How the pack works: what a delivery run does, the gates, the trust boundaries, devices and worktrees.
Usage is in [Deliver a change](deliver.md) and [Setup](setup.md); every policy key is in [Project policy](policy.md).

**Contents**

- [Overview](#overview)
- [What a run does](#what-a-run-does)
- [Why one implementer](#why-one-implementer)
- [Oracle desk and confidentiality](#oracle-desk-and-confidentiality)
- [Several oracles](#several-oracles)
- [Physical radio](#physical-radio)
- [Issue intake and triage](#issue-intake-and-triage)
- [Analysis in an oracle repository](#analysis-in-an-oracle-repository)
- [Devices](#devices)
- [No leftover worktrees](#no-leftover-worktrees)
- [Refresh of open PRs](#refresh-of-open-prs)
- [Layout](#layout)
- [Project policy: `.archon/radio-cps-factory.json`](#project-policy-archonradio-cps-factoryjson)
- [Where each rule comes from](#where-each-rule-comes-from)
- [Reuse of Archon's bundled workflows](#reuse-of-archons-bundled-workflows)
- [See also](#see-also)

## Overview

- `radio-cps-factory` is an Archon 0.21 workflow pack for one kind of project: radio programming software (CPS) built from a reverse-engineering oracle.
- It delivers one change per run as a signed branch and, by default, a PR.
- It never merges and never force-pushes.
- Agents never access a device; the physical radio is used only in a radio session planned with the operator, after the candidate was validated against the project and the oracle.

It replaces the earlier generic Factory pack for these projects. That pack stays in its own repository until a side-by-side comparison on real orders is done.

Archon's Console draws the pack from the `display:` words in each workflow: the phases and cards of a run, and a label and a line per node. The engine never reads them.

- The nodes that must not change the checkout declare `mutates_checkout: false`.
- These are the read-only agents `oracle-questions`, `specification` and the reviewers of the [code review](#code-review), and the gate nodes `questions`, `answers`, `spec-decide`, `spec-check`, `spec-result`, `review-start`, `review-findings`, `review-gate`, `verdict`, `result` and `radio-plan`.
- Archon compares the checkout's git-visible state before and after each of these nodes, and fails the node, naming the changed paths.
- Writes to the run's artifacts and inside `.git` (`git fetch`, `git merge-tree`) do not count.

## What a run does

`rcf-deliver` takes one request. How to start and answer a run is in [Deliver a change](deliver.md).

The diagram shows one delivery run: the gates that decide, the agents that propose, and the points where the owner acts.

```mermaid
flowchart TD
  preflight["preflight, init, denials (gates)"] --> request["request gate"]
  request --> baseline["baseline gate: checks on the base commit"]
  baseline --> desk["oracle desk: oracle-questions, rcf-oracle, answers (only with an oracle)"]
  desk --> specify["specification (agent), spec-check (gate)"]
  specify -->|"questions or approval needed"| review["spec-review: the owner decides"]
  review -->|"rework"| specify
  specify -->|"stopped"| specstopped["spec-stopped: run cancelled"]
  review -->|"reject without text"| specstopped
  specify -->|"passed"| start
  review -->|"approve"| start
  subgraph rounds["rounds"]
    start["start gate: merge the target"] --> implement["implement, implement-opus (agents)"]
    implement --> checkpoint["checkpoint gate: revert, generate, scan, commit, checks"]
    checkpoint --> qa["qa (agent), qa-run (gate)"]
    qa --> review_code["code review: route, lenses, verifiers (agents), review gates"]
    review_code --> verdict["verdict gate"]
  end
  verdict -->|"repair or sync"| start
  verdict -->|"more paths, a question or kept review findings"| path["path-review: the owner decides"]
  path --> start
  path -->|"reject"| finish
  verdict -->|"ready"| radio["radio-plan (gate), radio-session (operator), radio (gate): only for radio checks"]
  verdict -->|"stop"| finish
  radio --> finish["finish"]
  finish --> result["result gate"]
  result -->|"ready"| publish["publish gate: leak filter, push without force, draft PR by default"]
  publish -->|"a PR to the target branch"| ci["ci gate: wait for the checks, mark ready only when all pass"]
  result -->|"not ready"| escalated["escalated-stop: notice, run cancelled, nothing pushed"]
```

The steps in detail follow.

### 1. Preflight

Preflight checks:

- Archon 0.21.x
- git 2.40 or newer
- the project policy as it is now on `target_branch` (fetched from `target_remote`, not the run checkout's copy: an adopted old branch must not bring older rules; a difference is recorded and shown in the full specification, `00-specification.md`)
- the automation signing identity (a test signature made with its key must verify against its allowed signers)
- the deny lists
- device isolation
- `gh` when the policy publishes PRs, and the forge: the run's repository is the one `target_remote` pushes to, and the account of Archon's forge (recorded as `forge_actor`) is the automation account's when `FACTORY_GH_TOKEN` is set, and the App's `<slug>[bot]` in App mode ([Forge credentials](#forge-credentials))
- the oracle path
- the agents' read denials (see [Read denials](#3-read-denials))
- at least `min_free_gb` of free disk and at most `max_worktrees` worktrees

The policy check refuses an unknown key, a value of the wrong type and a `requirement_pattern` with capture groups.
Any problem fails the run before an agent starts; see [Failed node](#failed-node).

### 2. Init

**What init records and stacks**

Records the policy and the oracle fixture digests, and stacks on the open `rcf-deliver` PR stack (policy `stack`).

**The run's branch**

- With publication `pull-request`, init first puts a checkout whose branch does not start with `archon/task-rcf-deliver-` on the run's branch, `archon/task-rcf-deliver-<first 8 characters of the run ID>`, created at HEAD: Archon names the branch of a [run started through the API](setup.md#start-a-run-through-the-api) otherwise, and publish, the ready rule and the refresh know a run by this name. A run on the branch of its own open PR stays there. If the branch cannot be created, or the remote cannot be asked, init stops the run.

**When it does not stack**

- A run from an issue (input `issue`) does not stack: an issue is a separate request, so the run builds on `target_branch` unless `target_ref` names a base.
- A run whose branch already has an open PR (for example `--adopt` of an earlier run, to merge the target into its PR) does not stack: it keeps its checkout and builds against that PR's base. Archon refuses to adopt a run that was [started through the API](setup.md#start-a-run-through-the-api).
- Such a run with a `target_ref` that does not contain its branch's commits stops at init: the reset would drop the PR's commits and the push to the PR could not succeed.
- It finds the pack's PRs by the run line of their body, not by branch names, which differ between Archon 0.14 and later versions.
- When several independent stacks are open, it stops before agents start and names their last PRs; run again with `target_ref`.

**Seed copy**

- With the inputs `seed` and `seed_paths`, it copies the named files of an allowed seed project at one commit into the run's artifacts (`seed/`, `seed.json`).
- Every round checks the copy against its digest in the run state and copies it again if it changed.
- `finish` removes the copy.
- A run stopped at the specification is cancelled and skips `finish`; the gate removes the copy there before the run ends.
- Any other cancelled run skips `finish` and keeps the copy in its run artifacts.

### 3. Read denials

Node `denials`.

**The rules**

The gate writes `.claude/settings.json` into the checkout with permission deny rules: `Edit` for the settings file, its `.gitignore` and the skill folder (below), and `Read` for each of these:

- the pinned oracle clones (`~/.archon/radio-cps-factory/oracles/`);
- each oracle source that is a local directory;
- the signing folder and identity file;
- the bench job signing key (`FACTORY_BENCH_JOB_KEY`);
- each deny-list file;
- Archon's environment files (`~/.archon/.env` and its copies `.env.*`, and the repository's `.archon/.env`).

Each path is written as given and resolved.

**The skill**

The gate also copies the pack's frozen plain-technical-english skill (`.shared/skills/plain-technical-english/`) to `.claude/skills/plain-technical-english/` in the checkout, with a mark file `.rcf-pack`. The agent nodes that write prose for people name it as optional (`skills:`). Archon 0.19 searches no pack folder, and a node with `settingSources: [project]` finds skills only in the checkout's `.claude/skills`. Do not install the skill into a user skill folder (`~/.claude/skills`): `archon validate` then rejects these nodes. The skill is optional, so the gate skips it without an error when it cannot place it: the pack has no copy, `.claude/skills` is a link or a file, or the project has its own skill of that name, which wins.

**Kept out of git and artifacts**

- That `.gitignore` hides both files and the skill copy from git: no commit carries them, and they are no change of a round or of a read-only node.
- A file the agent staged with `git add -f` leaves the index again before every gate commit and after every agent.
- Every agent node of `rcf-deliver` loads project settings only (`settingSources: [project]`), so it reads these rules and no user settings.
- The paths appear in no workflow file, artifact or run state.

**Preflight and cleanup**

- Preflight refuses a checkout where the gate cannot write the file (the project tracks `.claude/settings.json` or `.claude/.gitignore`, an untracked `.claude/settings.json` of someone else, a linked `.claude` folder), a path that a rule cannot hold (a space or a pattern character), and a pack whose agent nodes do not all set `settingSources: [project]`.
- `finish` removes both files and the skill copy, and so does the gate of a run stopped at the specification.
- The node runs again on every resume (`always_run`), before the failed node runs again, so no agent runs without its denials.
- A run cancelled any other way keeps the files in its worktree; they hold paths only.

### 4. Baseline

**What runs**

- Runs the policy's `checks` and every oracle's checks on the checkout as init left it, before any agent starts.
- They run as the checkpoint runs them: no device access, no factory secrets, logs in the run's artifacts (`baseline/`).
- No `generate`, `qa_setup` or radio command runs.
- Afterwards the gate restores tracked files and removes created files, as after a checkpoint; ignored files stay.

**A failing check**

- The request gate (node `request`, no agent) runs before the baseline: a run from an issue records the check IDs of the issue's `Baseline failing:` line ([Failing baseline checks](intake.md#failing-baseline-checks)). It also exports the seed of the issue's `Seed:` and `Seed paths:` lines ([Seed lines](intake.md#seed-lines)).
- A failing check that the line does not name, or a named check that gave no result (for example an oracle check that could not run), fails the node, which names each such check ID with its log, like a preflight problem.
- A timeout is a failure of the check.
- A run adopted onto an open PR runs the failing checks again on the merge of the current target into the checkout (on the target tip when that merge conflicts), in a state it undoes. A check that passes there is not a failure: `baseline.json` and the node's output list it under `fixed_on_target` with the branch head and the target commit, and the sync merge brings the fix in. A check that fails there too stops the run as above. A fresh run never runs its checks twice.

**Going on with a failing baseline**

Two ways go on with a failing baseline, for an order that repairs the target:

- The issue line lets only the named checks fail: the status is `ALLOWED`, the run state records which of them failed (`allowed_failing`), and the owner approves them with the specification.
- The input `baseline=continue` lets every failing check through.

In both, the run state records the failing check IDs (`baseline`), and every round's brief names them as `baseline_failing`.

- With `reuse_spec`, the reused specification must have shown every named check that fails, or the node stops the run.
- The checkpoint still decides every verdict.

**Reuse of a pass**

- A pass is stored in the project's state document `rcf/baseline`, keyed by the base commit, the policy digest and the oracle fixture digest (the newest 40 passes).
- A later run with the same key runs nothing and records `reused_from`, the earlier run's ID.
- A failure is never stored or reused, with or without named checks.
- The `baseline` node does not declare `mutates_checkout: false`: checks change ignored files.

### 5. Oracle desk

Only with `oracle.enabled`.

- An agent lists the protocol facts the change needs.
- The `rcf-oracle` child workflow answers them from the oracle, and only filtered answers come back (see [Oracle desk and confidentiality](#oracle-desk-and-confidentiality)).

### 6. Specification

Runs on opus.

**What it holds**

Requirements `REQ-n`, each traced to the project's spec IDs or marked `new`, with acceptance criteria and a verification method: `test`, `oracle` or `check:<id>`.

**Gate checks**

- The gate stops the run on open questions, unknown spec IDs, a protected path or missing safety requirements.
- It runs the outbound leak filter of publish on the text that publish sends: the title, the commit message, the summary, the OpenSpec change directory, and each requirement's ID, spec IDs and verification method.
- A finding is a gate problem with the field and its reason codes, so the specification is reworked before any round runs.

**When the owner is asked**

- The owner is asked when the specification has decisions, new dependencies or safety paths, or when the order is large (more than `approve_over_requirements` requirements or `approve_over_affected_paths` affected paths).
- The owner is always asked when checks named in the issue fail on the base commit: the gate puts them into the specification as `baseline_failing_allowed`, inside its digest, and the owner approves or rejects them.
- To change them, reject the specification without text (a rejection with text reworks it with the same checks), edit the issue line, then remove the label and add it again. With the pack's binding, adding the label starts the new run; start it by hand only without a binding.
- The owner's text at approval becomes `owner_decision` in the approved specification, inside its digest, and the implementer and QA follow it.
- The owner sees a short plain ask ([Ask format](#ask-format)); the full specification with its requirement table is `00-specification.md` in the run's artifacts, and for a product project from an issue also a comment on that issue. The approval binds to the spec digest, never to the ask.
- The owner texts that caused a rework (answers and feedback), in order, become `owner_answers` (a list) in the same specification. The leak filter checks all of them first; a withheld text is not used and the owner is asked again; when the specification needs no owner approval nobody can be asked, and the run stops with the reason codes. Later text wins over earlier text.

#### OpenSpec change directory

- Init reads the base tree once and records the OpenSpec facts in the run context (`openspec`): whether `openspec/` has tracked files, its `openspec/config.yaml`, the active changes (the directories under `openspec/changes/` except `archive`), and the ones of the run's issue (named `<issue>-<slug>`).
- For a project with `openspec/`, the specification and oracle-questions agents read the config and the capability specs of the affected area.
- The specification names its change directory in `change_dir`: `openspec/changes/<issue>-<slug>/`, or `openspec/changes/<slug>/` for a run without an issue. It lists `<change_dir>**` in `affected_paths`.
- The gate refuses a missing `change_dir`, one of another form or outside `openspec/changes/`, a symlink, one missing from `affected_paths`, a second change while the issue has an active one, and more than one active change of the issue. When the issue already has an active change, the specification must continue it.
- The run has an OpenSpec change to archive when a requirement has `spec_change` or is `["new"]`, or when its `change_dir` is already active. The review then shows `OpenSpec change: <dir> (new)` or `(continued)` and that the run archives it; otherwise it says that no OpenSpec change is written. Its requirement table marks each `spec_change` requirement `(changes spec)`. The approved specification carries `change_dir`, and `reuse_spec` keeps it.
- A requirement may set `spec_change: true`: it adds or alters behaviour that an ID in its `spec_refs` describes. `["new"]` always declares a change of behaviour, so the gate refuses `spec_change` there, refuses any value but `true`, and refuses the field in a project without `openspec/`. `reuse_spec` keeps it with the requirement.
- When a requirement has `spec_change` or is `["new"]`, the implementer writes the change in `change_dir` (proposal, delta specs, tasks, design when needed), runs the project's own spec check from the policy's `checks`, and archives the change into `openspec/specs/`. It also archives a `change_dir` that was already active when no requirement declares a change. Otherwise it writes no change. The pack runs no OpenSpec tool.
- Every round's checkpoint adds the check entry `@openspec` at the commit, beside the policy's checks. The gate makes it from the tree and the run's own files (`own_files` against the round's `reference_commit`, else `base_sha`); it never reuses an earlier result. When the PR also holds an earlier run's commits, because the run carries a kept local branch or continues its own open PR, the gate uses the PR's diff instead (`git diff <reference>...HEAD`), and only the IDs at the reference commit count as known. The rules and the PR line then cover the earlier commits too. It fails when an active change under `openspec/changes/` is left that the target does not have (the run's own `change_dir` always counts), when an ID in the `spec_refs` of a `spec_change` requirement sits in no spec file the run changed (`spec_index`, the IDs of each spec file at init and at the reference commit), and when a `["new"]` requirement finds no requirement ID that is new against both in a spec file the run changed. Each failure line names the change directory, or the requirement, the ID and its spec file. A failing `@openspec` reaches the next brief's `failing_checks` like any check, and a round without it is not validated.
- The checkpoint record keeps `openspec`: the changes archived (every directory under `openspec/changes/archive/` that the reference commit does not have and that holds a changed file, whatever its name), the IDs added, the IDs modified, and the changed spec files that no requirement declares (`undeclared`). The PR body shows it as `**OpenSpec:** archived …; added …; modified …; changed spec files that no requirement declares: …`, without the empty parts. `no archived change` stands in the first place when the run changed a spec file and archived no change. The line is `no OpenSpec change (no new behaviour)` only when the run changed no spec file and archived no change. The undeclared files and a missing archive are information for the reviewer, not a failure. Publish scans the whole body with the leak filter.
- A project without `openspec/` runs as before: the gate refuses `change_dir` and `spec_change`, its specification has no such fields, and its checkpoint has no `@openspec` entry.

#### Companions

- The specification agent has a `co_changes` tool.
- Given its `affected_paths`, the gate reads the last 400 commits without merges, skips commits with more than 300 files, and lists each existing file outside the paths that changed together with one of them in at least 3 commits and in at least three quarters of that path's commits, with the counts.
- The agent adds the ones the change needs.
- The gate lists the companions still missing in the owner's review as information; they never stop the specification.

#### Rework

- The specification runs in a loop.
- Gate problems alone go back to the specification agent without the owner.
- When the specification has questions, the owner answers in the approval text and the specification is reworked with the answers.
- When it needs approval, the owner approves, rejects with text to get a reworked specification, or rejects without text to stop.
- At most 3 reworks; after that a stop goes to the owner and ends the run.
- Each reworked specification is checked again and gets its own digest and approval.
- The owner's answers and feedback reach only the specification agent on this machine, without a leak scan; what leaves the machine is filtered at publish.
- When the leak filter withholds an approval text, one more specification round returns the same specification so the owner is asked again.

### 7. Rounds

At most `max_rounds` implementation rounds, plus at most `max_qa_retries` QA-only retries, two sync rounds, at most `max_review_rounds` rounds that the [code review](#code-review) starts and the rounds the owner approves.

#### Merge the target

- The gate merges the latest target into the candidate (a signed merge commit, never a rebase).
- Conflicts go to the implementer.
- While conflict markers remain, the checkpoint commits nothing and keeps the merge open, so the next round can resolve it.

#### Implementers

- The implementer works with a sandboxed shell and can start parallel read-only `explorer` subagents.
- It runs on sonnet and leaves `safety_paths` alone.
- When the specification touches safety paths, a second implementer on opus follows in the same round and changes only safety-path files; the handoff gate first undoes sonnet's edits there, and the checkpoint restores every other file opus changed to sonnet's version. The handoff record (each changed file's version) stays in the round's artifacts; the run state keeps its digest, so a large order stays within the state limit and a changed record fails the gate.
- Undone edits go back to the round's base: with an open merge, that is the merge result, so the target's changes and conflicts stay.

#### Checkpoint gate

**Clean up and revert**

- First removes what the agents' sandbox leaves where they ran commands: each untracked `.claude` folder that holds only empty `.cc-writes` folders. git never commits them, but the project's checks would see them.
- The QA gate does the same before it runs QA's tests.
- Then it reverts edits to protected paths and `.factory-qa/`, back to the round base: with an open merge, that is the merge result, so the target's changes to those files stay.
- A restore removes what is at the path and writes a new regular file with the base content and mode; it never writes through a symbolic link.
- When a directory in the path is a symbolic link, or a directory is at the path, the gate refuses and the node fails.
- In an order without safety paths, a safety-path edit is out of scope like any other, and the verdict stops the run.

**Generate**

- Runs the policy's `generate` commands, outside the agents' sandbox and without device access, for files the agents cannot produce there (a lockfile, for example).
- A command runs when the round changed a file in its `when_changed` globs.
- It keeps only its `outputs`: any other file it changed is put back, and a failed command keeps nothing and fails the round like a check.

**Scan and commit**

- Scans every changed file under its real name, as git lists it: each added line, the name of a new file, and the whole content of a binary file.
- Discards a file with a finding, and an entry it cannot read (reason code `unscannable`); a discarded file is never committed.
- Commits with the automation identity.
- Runs `checks` and `oracle_checks` without device access.

**After the checks**

- Then undoes what they left in the checkout: a tracked file a check changed goes back to the commit, a file a check created goes, and the record lists them in `cleaned`.
- Ignored files stay (build output, caches).
- Otherwise the next round would commit a test report or a failure screenshot outside the approved paths.
- Verifies that the oracle fixtures are unchanged.

**Reuse of check results**

- When a round commits nothing (a QA retry, or a path approval that only validates again) and the last checkpoint of the run passed at the same commit with the same policy and oracle fixtures, the gate reuses that checkpoint's check results instead of running the checks again; the record names the earlier round in `reused_from`.
- A failed result, a new commit, a changed policy or fixture, or a generate command that wrote a file always runs every check.

#### Independent QA

**Tests and coverage**

- Independent QA writes tests under `.factory-qa/` from the specification.
- The gate runs them at the exact commit, computes coverage for every requirement, then deletes them.
- The next round's brief names each failing QA test with its requirements and the end of its output (`qa_failures`, at most six), never QA's files.

**QA retries**

- A requirement without a test is QA's gap: QA runs again on the same commit, without a new implementation, and tests that already passed at that commit still count.
- A target that advanced and merges without conflicts keeps the round a QA retry; QA tests the merge commit.
- With conflicts, or a merge commit that a project hook rejects, the implementer works and the round counts against `max_rounds`.
- When the previous round also reported files in `outside_scope`, the implementer runs in that retry round, so it can revert them or return `BLOCKED` with them in `needed_paths`; the round still counts as a QA retry and not against `max_rounds`.
- The same holds for a refused QA test, unless a valid QA test failed or QA reported a defect: then the implementer repairs first, and QA fixes its tests in the next round.
- An earlier test that fails at a new commit only because of files the target merge changed (the gate runs it again with those files at the version where it passed, again with the run's own files at the target's version, and once more with only the merge; it is stale when it passes the first two and fails the third) is `stale_after_sync` in `qa.json`: it goes back to QA as a QA retry, not to the implementer. A test of the run's feature, or a run file that depends on a changed target file, stays a product failure.
- A QA change outside `.factory-qa/` always makes QA run again, because its tests ran on a changed tree.

**Earlier tests**

- On a new commit, for example after a repair round, the gate runs the earlier passing QA tests again from their saved files, and they count when they pass at that commit.
- QA writes tests for every other requirement; a test whose file QA writes again, or whose id it reuses, replaces the earlier one.
- An earlier test that QA lists again unchanged (same id, argv and cwd) without writing its files is no replacement: it still counts.
- The brief names `reference_commit`, the target tip the candidate has merged, and `reference_moved` when a sync moved it since the last round. A QA test of "unchanged" or "identical" content compares with that commit, never with the run's base.

**Setup commands and time limits**

- The `qa_setup` commands are binding: when one fails, or has no record of a pass at the commit, QA fails.
- The round is not ready, and the next round's brief names the command and its log as a defect.
- The `timeout_seconds` of QA tests (default 300, at most 1800 each) must add up to at most 6900 seconds, with the earlier tests that run again at a new commit; the gate refuses a longer list as a QA defect before any test runs.

**Where a test runs**

- A QA test may name `cwd`, a folder inside the checkout to run in (for a package with its own test configuration).
- The gate then reads its `.factory-qa` paths from that folder, and every one must still lead into `.factory-qa/`.
- A test may name a folder inside `.factory-qa/` that holds a file QA wrote instead of a file (`pytest .factory-qa/py`), or run in such a folder without naming a file (`cargo test` in QA's own crate): the tool finds only QA's files there.
- A re-run on a new commit restores that folder.

**QA's self-check**

- Before it returns, QA calls its `qa_check` tool with its test list: the gate applies the same rules without running a test and returns the problems it would report and the requirements with `verification: test` that no valid test covers, counting earlier passing tests.
- The QA gate still decides.

#### Code review

A round whose checks and QA passed gets a code review before the verdict. The rules are in `rcf.py` (`review_start`, `review_findings`, `review_gate`).

**What is reviewed**

- The run's own change: the diff from the run's base to the candidate commit, without the target's changes that rounds merged in. The base is merged with what the candidate has of the target (`git merge-tree`), and the candidate is compared with that tree. The scope is never a PR, and no agent chooses it.
- After a [stack parent](#stack-parent-merged-and-kept) was merged by squash or rebase, its lines stay out of the review. Until the candidate merges the target, it is compared with the parent commits it has; after that, the target's version of the parent's lines counts.
- Commits that the run did not make are not reviewed, also those it carries from an earlier run ([Continue an escalated run](deliver.md#continue-an-escalated-run)). Earlier runs' findings are not loaded.
- A later review gets the previous findings and the correction since the reviewed commit.
- A commit that was already reviewed is not reviewed again. Its result stands, for example in a QA retry or a round that changed nothing.
- Without a change of its own, or with no change since the reviewed commit and no open finding, the review passes without agents.

**Reviewers**

- A route agent picks the lenses `seams`, `code`, `tests`, `errors`, `docs` and `ux`. The gate adds `code` every time, and on a later review each lens with an open finding.
- The approved specification is the contract of the review.
- Reviewers only read: their tools are Read, Grep and Glob, with the project settings only ([Read denials of the agents](#read-denials-of-the-agents)). They have no shell, no network and no tool that reaches a forge, and Archon fails a node that changes the checkout. So the review posts nothing, and a lens judges from the source without running code.

**Findings**

- A finding names a file and a line in a hunk of the reviewed diff. On a later review a new finding must lie in the correction; one that raises an open finding again may lie anywhere in the diff. A finding about missing code names the changed line where it belongs.
- The gate refuses a finding without such a line, with an empty text or without the fields of a finding. One exception: a blocking finding in a file of that diff, whose line is outside the hunks, is taken and marked as not in the diff (`in_diff: false`). The verifiers judge it, and their `belongs` vote demotes it when the change did not alter that code.
- A refused finding does not block and is not published. `findings.json` and the report keep its lens, number, severity and reason codes, and, when it has the fields of a finding, its file, line and text. The PR body counts the refused findings and the blocking ones among them.
- Other slips do not refuse a finding: its text is made one line of at most 300 characters, and an unknown requirement or earlier finding is left blank.
- Three independent verifiers judge each blocking finding. It is `disproved` when two say it is not real, `pre_existing` when two say it was there before the change, else `kept`. A verifier without a vote upholds it.
- A kept finding stays open until its lens or the `code` lens resolves it. A lens that raises it again replaces it; the new finding closes it when it is only a note or the verifiers demote it.
- `rounds/<n>/review/<commit>/` holds the diff, `findings.json` and `report.md` of the review of that commit. A round that is opened again does not write over a finished review.

**Kept findings**

- The verdict is not ready, and the next round's brief names them (`review_findings`, at most 20). The implementer fixes each one or says in its notes why it is wrong.
- These rounds count against `max_review_rounds` (default 2), not against `max_rounds`.
- A round that changes nothing gets no new review. Below the limit it stops the run for no progress; at the limit the owner is asked.
- At the limit the owner is asked (`path-review`). Approval, with or without text, opens one more round that repairs them; the text goes through the same leak filter and limits as an answer to a [blocked implementer](#blocked-implementer). A rejection stops the run. There are at most two such questions per run; after that the run stops. A run with kept findings never publishes.

**A review that does not finish**

- A failed route, lens or verifier node fails the round like every [failed node](#failed-node): Archon skips the gates after it, and a resume repeats the round.
- The verdict refuses a validated round without a finished review of its commit.

#### Verdict

- The verdict is ready, repair, or stop (blocked, no progress, round limit or review limit).
- Ready needs every policy and oracle check to pass at the candidate commit, those that failed on the base commit included, and a [code review](#code-review) of that commit without a kept blocking finding.
- No progress means: the same commit, the same failing checks (by id and exit code: at the same commit their output differs only by noise such as build-cache lines) and the same QA coverage as the previous round, and the checkpoint withheld or reverted nothing that the previous round did not already lose.
- A file that the leak filter withholds for the first time gets another round, so the implementer sees its reason codes.

#### Scope

**What counts**

- A round is ready only when the run's own commits stay inside the approved `affected_paths`.
- A merge commit of the run counts too: the checkpoint commits the work of a round that merges the target inside the merge commit.
- The gate merges the two parents again and counts every file in which the merge commit differs from that plain merge, and every file that the plain merge leaves in conflict.
- Files that only the target changed do not count, and neither does a file that a later commit of the run reverted: only files the candidate still changes against its merge base with the target count.
- This needs git 2.40 or newer; when the plain merge cannot be computed, the verdict fails.

**Merge attributes**

Every merge of the target (the round's merge, this recomputation and the PR refresh) reads the target's `.gitattributes` (`git --attr-source`), so a file the project marks `merge=union` merges the same way everywhere, also on a branch cut before the project added the attribute.

**Owner approval of more paths**

- When a round changed other files and passed everything else, the run waits for the owner (`path-review`, as for a blocked implementer).
- If the owner approves, the gate adds the paths to the approved specification (`path_approvals`, with a new digest in the run state), and the next round validates the same work again without the implementer.
- If the owner rejects or doesn't answer, the run stops.
- Paths in `protected_paths`, safety paths of an order without them, and a third request in one run are never asked: those runs stop, and the owner continues with a new run from the branch.
- An approved round does not count against `max_rounds`.

**A round that is not ready**

- A round that is not ready also computes the out-of-scope files, without failing on them or asking the owner.
- The next round's brief lists them in `outside_scope`: the implementer reverts them, or returns `BLOCKED` with them in `needed_paths`.
- A blocked request includes every such file that the owner may approve, so the owner decides about all extra paths at once.

#### Unchanged candidate

- A round is ready only when the candidate has a commit that its base does not have; merge commits do not count.
- Otherwise the run stops, and `publish` refuses before any push.

#### Signatures

- A round is ready only when every commit the run made carries a good signature of the automation key.
- The run's commits are those after the commit the run started from that are not part of the target; its merge commits count.
- Commits of the target, of a stack parent and of a carried branch are not judged.
- A commit without that signature stops the run, and `publish` refuses before any push.

#### Rejected commit

- A hook that requires a commit trailer is met through the policy key `commit_trailers` (see the [policy table](policy.md#project-policy-archonradio-cps-factoryjson)).
- When a commit hook of the project rejects the gate's commit, the checkpoint records the hook's output and runs no check.
- The output goes through the leak filter and is cut to 2000 characters.
- The work stays in the checkout, uncommitted, and the next round's brief carries the message (`commit_rejected`).
- The same rejection twice in a row stops the run.
- A target that advanced is merged after the work is committed.

#### Blocked implementer

**The question**

- When the implementer returns `BLOCKED` and changes nothing, or needs paths outside `affected_paths`, the gate skips the checks and QA and the owner is asked in the same round (`path-review`).
- The [ask](#ask-format) shows the implementer's reason and notes, and the files it needs outside `affected_paths` (`needed_paths`), if any; both are one question. Its full detail, with the same parts unshortened, is `rounds/<n>/path-review.md`.
- A refused text asks again with the same full detail and the refusal as its first reason; nothing is posted twice.
- Work the implementer did before it stopped is committed; the checks do not run when the implementer needs paths, because they cannot pass without them.

**The owner's answer**

- The owner approves with text, approves without text, or rejects.
- Approval adds the needed paths to `affected_paths`.
- Approval text goes through the leak filter and the length limit of the specification approval (`OWNER_TEXT_MAX`); it is never cut.
- A text that fails either is refused and the owner is asked again (at most three refusals per run).
- The next round implements, and its brief carries the text as `owner_answer`.
- The prompts tell the implementer to make every change it can inside `affected_paths` before it asks for paths, and that `owner_answer` answers the question without making the task smaller. QA reads it too and tests the behavior it decides.
- Approval without text continues with the approved paths; for a question without needed paths it is refused like a failing text and the owner is asked again, because a plain retry only repeated the same question.
- A rejection or no answer stops the run.

**Limits**

- A question without needed paths is asked at most twice per run (`BLOCKED_QUESTIONS`); after that, and for needed paths that cannot be approved (protected paths, safety paths of an order without them, a third path request), a blocked round goes to a second round as before, and a second blocked round in a row stops the run.
- An answered round does not count against `max_rounds`.
- The same wait asks about kept findings at the [review limit](#code-review).

#### Stack parent gone

- When the branch the run builds on (the stack parent, or a published `target_ref`) is no longer on the remote, the gate checks whether its commits are in the target branch.
- If they are, its PR was merged and the run continues on the target branch.
- If they are not, a stack parent's PR is read from the forge (`gh pr view`, with the token rule of [Forge credentials](#forge-credentials)).
- When that PR is merged into the target branch, with any merge method, and the answer matches the parent (its number, base and head branch, a head revision that holds the parent commits the run has, and a merge commit in the target branch), the run continues on the target branch too.
- A failed call, an unreadable answer, one that does not match, or a head revision that this checkout never fetched (the parent got a commit after the run's last fetch) counts as not merged, and the stop names which; restoring the branch lets the next action fetch that head.
- A confirmed answer is kept in the run state once the action that confirmed it has written that state, so a later action whose forge read fails still continues on the target branch; a round start that fails before its state write keeps none.
- Otherwise, the gate stops at round start, verdict or publish, before any push, and names the branch: restore the branch on the remote and resume the run, or start a new run with `target_ref` set to this run's branch.

#### Stack parent merged and kept

**When it counts as merged**

- A repository may keep a branch after its PR is merged.
- When the tip of the branch the run builds on is in the target branch, the gate treats it as merged: the run continues on the target branch and the PR goes there.
- For a stack parent the forge's record of its PR counts too, as in the deleted case, so a squash or rebase merge is seen as merged.
- A published `target_ref` and a run that continues its own PR have no parent PR and keep the commit check only.

**After a squash or rebase merge**

- The sync round merges the target, and a conflict where both changed the same lines goes to the implementer like any sync conflict.
- The run's PR still lists the parent's original commits (no rebase, no replay), but its diff, and the own commits that the scope, signature and unchanged-candidate rules judge, hold only the run's changes.

**A PR published while the parent was open**

- It goes to the parent branch and is stacked: its description says to merge the parent first.
- GitHub moves it to the target branch when the parent branch is deleted; when the branch is kept, the owner changes its base.
- Its diff holds only the run's changes once the target is merged into it: the owner merges it into the PR's branch, by hand or, unless the PR's run was [started through the API](setup.md#start-a-run-through-the-api), with a run adopted onto the PR.
- The [refresh](#refresh-of-open-prs) (`rcf-refresh`, or `tools/rcf_refresh.py --apply`) does it too once the PR's base is the target branch, and pushes nothing that conflicts or fails a check.

#### Sync round

- When a round passes but the target advanced meanwhile (for example the stacked parent PR was merged), the candidate is not ready yet.
- The next round merges the target and runs the checks and QA again at the merge commit.
- The implementer works only on merge conflicts, or when the round changed files outside the approved `affected_paths`: the verdict then names them instead of saying "Validated", and the implementer reverts them or asks for them in the sync round.
- After two sync rounds the run stops.

### 8. Radio session

Only when a requirement verifies with `radio:<id>`.

- The run pauses and asks the operator to connect and prepare the radio, with the steps for each radio check.
- On approval, the gate runs the policy's fixed radio checks with only the radio's port open.
- See [Physical radio](#physical-radio).

### 9. Finish

Runs after success and failure. Removes QA scratch and the agents' read denials.

#### Failed node

- When a node fails (preflight, an agent error, a gate error), `finish` still removes the scratch, then `finish` and `result` fail with the failed node and its error.
- The run ends failed.
- Fix the cause and resume the run (through `archon serve` in App mode, `archon workflow resume --run <run>` in token mode; [Continue a run](setup.md#continue-a-run)): it runs the failed node again, then `finish` and `result`; or `archon workflow abandon --run <run>`.
- The escalation is only for rounds that ended with a verdict that is not ready.
- A run from an issue posts the failed comment on it (`issue-failed`, see [intake.md](intake.md)), except at a provider usage limit. A run that failed before `request` (`preflight`, `init`, `denials`) comments on the run's input `issue`, and posts nothing without it.

#### Escalation

- When the rounds end without a ready candidate, `result` sends the escalation notice with the reason, and the run ends cancelled at once (`escalated-stop`), without a wait: an acknowledgement changed nothing, and a waiting run keeps its worktree and blocks pack updates.
- Nothing was pushed.
- The detail stays in the run's artifacts.
- To continue, start a new run from the run's branch with the fix or decision in the request.

#### Provider limit

- When only the agent provider's usage or rate limit failed, Archon resumes the run itself when the limit resets (`workflows.autoResumeOnQuotaReset`, on by default).
- The loop starts the round again under its own number; a round without a verdict uses no round budget and is counted once (also as a sync round, a QA retry or an approved-paths round).
- Edits that the failed attempt left in the checkout are not the round's base: the round keeps the base of its first start, so the gates still undo those edits on protected paths, `.factory-qa/` and safety paths.
- When the failed attempt got past the handoff, the gate first puts the files outside safety paths back to the handoff version.
- If Archon does not resume it, resume it by hand: through `archon serve` in App mode, `archon workflow resume --run <run>` in token mode ([Continue a run](setup.md#continue-a-run)).

### 10. Publish

- Leak filter on the PR title, body and commit messages, then a push without force and a draft PR.
- The policy key [`publication`](policy.md#project-policy-archonradio-cps-factoryjson) chooses what follows the scan: `pull-request` (default) does that; `push` pushes the branch and opens no PR; `none` pushes nothing and keeps the branch local.
- `publish` always leaves the PR a draft and never marks one ready.
- The PR body names the checks that failed on the base commit and pass at the candidate (`Repaired baseline checks`).
- It summarizes the [code review](#code-review) and lists its notes and demoted findings (at most 60). Each line passes the outbound leak filter on its own; a line that does not is left out and counted with its reason codes.

**An existing PR**

- When the run's branch already has an open PR to the same base (a run that brings that PR up to date), the push updates it and the PR text becomes a comment on it (one per run, marked `<!-- rcf-publish <run id> -->`, so a repeated `publish` updates it); a PR that is ready goes back to draft before the push, because the push starts its checks again.
- An open PR to another base stops before the push.
- The PR body says in one sentence that the PR stays a draft until its checks have passed (and, for a stacked PR, until its base is merged).

**Credentials and refusal**

- Push and `gh` calls use the automation account's token when `FACTORY_GH_TOKEN` is set (see [Secrets of the factory](#secrets-of-the-factory)); the PR itself is read, opened, commented and drafted through [typed forge calls](#forge-credentials).
- With `publication: "pull-request"`, a forge account or repository that does not match stops before the push.
- A refused push, `gh` call or forge call fails the step; the gate tries no other credential.
- Otherwise the run escalates: the notice names the reason, and the run ends (see [Escalation](#escalation)).

#### Ready rule

`pr_ready` in `rcf.py`; issue #203.

"ready" means good to merge, so the pack marks a PR ready only when all of these hold.

**All of these must hold**

- Its base is `target_branch`, its head is a run branch of the caller's workflow and it is not from a fork: `archon/task-rcf-deliver-…` by default, `archon/task-rcf-analyze-…` in `rcf-analyze`'s `ready` node ([Publication](analyze.md#publication)).
- It does not carry the label `factory:conflict`, which the [refresh](#refresh-of-open-prs) sets and a person removes. A green head can still fail its checks once merged with the target.
- Its head commit is the commit the caller expects: the commit `publish` pushed, or, for the later paths, the head that the same `gh pr view` call shows.
- GitHub shows no conflict with the base: `mergeable` is `MERGEABLE` and `mergeStateStatus` is not `DIRTY`; `UNKNOWN` means "not yet", never "yes".
- Every check of the head commit has finished, none failed, was cancelled, timed out or needs action (success, skipped and neutral pass), and at least one check exists.
- The policy key `ci_checks: false` says the project has no CI and skips this last point only.
- Anything the pack cannot read keeps the draft.

**Result of the rule**

The rule returns ready yes or no, reason codes, and the names of the checks that failed or have not finished; it reads plain dicts, so tests need no GitHub.

#### Checks gate

- Node `ci`, after `publish`.
- It runs only when `publish` reports a PR to `target_branch` (`ci_due`).
- It reads the PR every 30 seconds until the rule says ready, a check failed, the PR conflicts or carries `factory:conflict`, or `ci_wait_seconds` have passed (`0` reads once).
- A PR without checks yet counts as not finished, so the gate keeps waiting.
- When the rule says ready, it marks the PR ready (`pr.ready`); otherwise the PR stays a draft, and a PR that is ready goes back to draft (`pr.draft`).
- The node passes in every case: a red CI does not fail the run.
- It writes `draft` and `ci` (`status` GREEN, RED, PENDING, UNREADABLE or SKIPPED, `failed`, `unfinished`, `reasons`) to `publication.json` and the run state, and sends one notice with the check names, each cut to 40 characters, at most ten.
- When the forge cannot change the draft state, the PR keeps its state and `publication.json` records the error.
- The node's timeout covers the longest `ci_wait_seconds` plus the gate margin.
- The wait is `wait_for_ready` in `rcf.py`, which the refresh uses too; `settle_pr_ready` adds the draft change. `rcf-analyze`'s `ready` node (`analyze.publication_ready`) calls `settle_pr_ready` for the result PR.

#### Later ready paths

- Preflight, and `tools/rcf_ready.py` on demand, apply the same rule to every open factory draft with base `target_branch`, not only stacked ones: a stacked PR whose parent was merged (GitHub retargets it), and a PR whose checks finished after its run.
- Preflight records the result in `preflight.json` as `ready_drafts` (`ready`, `waiting` with state and reasons, `errors`); a `gh` or forge failure while it applies the rule leaves the PR a draft and never stops the run.

#### CI on drafts

- The project's CI must run on draft PRs.
- A CI that skips drafts reports no check, so the PR never leaves draft.
- Let the CI run on drafts, or set `ci_checks: false`.

## Why one implementer

- The earlier Factory pack split each order into up to three parallel workers in separate worktrees, then merged their patches.
- That cost file ownership rules, plan interfaces, an integration-repair agent, an integration lock and trial merges.
- About a third of its fixes were in that machinery.
- The design assumes small orders, and their parts share files: spec notes, dictionaries, fixtures.
- The split saved little and failed often.

v2 has one implementer per run. Parallelism is still available in two places:

- **Inside a run**: the implementer starts several `explorer` subagents in the same checkout. Nothing has to be merged.
- **Across runs**: different projects run at the same time. Keep one run per repository, and about three runs per machine: heavy parallel builds made timing-sensitive tests fail.

## Oracle desk and confidentiality

Confidential knowledge from an oracle must never reach a project repository. Confidential means:

- names of vendor tools,
- raw captures and data dumps,
- personal data from radio memories (callsigns, names, channel names, IDs),
- how something was found.

Archon may keep its local records of oracle runs. They stay on the machine.

The diagram shows what the leak filter scans, and where. The labels name the scan of each step, or say that there is none.

```mermaid
flowchart TD
  oracle["oracle: confidential"] --> answer["rcf-oracle agent: read-only"]
  answer -->|"filter node scan, then the parent's scan"| agents["delivery agents"]
  approval["owner's text at an approval"] -->|"leak filter"| agents
  feedback["owner's specification answers and rework feedback"] -->|"no scan"| spec["specification agent"]
  spec -->|"spec-check scans only the text publish sends"| agents
  agents -->|"checkpoint scan of changed files"| commit["commit on the run's branch"]
  commit -->|"publish scan of PR title, body, commit messages"| github["GitHub"]
```

How the pack keeps it out:

| Layer | Mechanism |
| --- | --- |
| Separate run | `rcf-oracle` is a child workflow with its own run record and artifacts. Its `returns:` node is the filter, so the parent receives only the filter's output. |
| Narrow agent | Read, Grep and Glob only. No shell, no network, no user settings. |
| Typed answers | Facts with a fixed property list and length limits, fixture IDs from the exported manifest, a note of at most 200 characters. No free text beyond that. |
| Deterministic filter | `leakguard.py` checks every string; one hit withholds the whole answer ([Deterministic filter](#deterministic-filter)). |
| Second filter | The parent filters the child's result again before it uses it. |
| Outbound | Changed files and outbound text are scanned before anything leaves ([Outbound scans](#outbound-scans)). |

### Deterministic filter

- `leakguard.py` checks every string against the deny lists and detectors for byte dumps, hex and base64 runs, paths, data file names, emails, callsigns, numbers of seven or more digits, MAC addresses and method words (capture, sniff, trace, decompile, …).
- A hex run counts from 48 digits, so a git commit SHA passes; a base64 run needs both an uppercase and a lowercase letter, so a lowercase repository path passes.
- One hit withholds the whole answer.
- It never redacts, and its findings carry reason codes only.
- For a file the checkpoint withholds, the finding also names the line numbers, and the gate keeps the implementer's version in the round's artifacts (`rounds/<n>/withheld/`), which stay on the machine and are never committed.
- The implementer changes only those lines.

### Outbound scans

**Changed files**

- Every round's changed files are scanned under their real names: the added lines for deny terms, home paths and emails, the names of new files for deny terms, and the whole content of a binary file (a file with a NUL byte) for deny terms and home paths.
- A file that fails is restored and never committed.

**PR title, body and commit messages**

- The PR title, body and commit messages get a wider scan: deny terms, byte dumps, hex and base64 runs, paths, data file names, emails and callsigns.
- It leaves out the detectors for long numbers, MAC addresses and method words on purpose.
- One hit stops publication and nothing is pushed.

**Allow lists**

- The policy key `leak_allow` exempts exact callsign-shaped tokens from the callsign detectors here and in the owner's text, never in oracle answers.
- The policy key `leak_allow_literals` lists exact strings, such as a repository URL that holds a deny term, that every scan except the oracle answers' masks before it runs: in changed files, file names, the owner's text and outbound text.
- Each needs a `/`, so a bare term can never be allowed; the term stays withheld everywhere else.

### Read denials of the agents

- The Claude sandbox's `denyRead` restricts the shell, not the Read, Grep and Glob tools.
- A permission deny rule `Read(//path/**)` blocks those three, and with the sandbox on, Claude Code also adds it to the shell's read denials.
- So the delivery agents get such rules for the oracle clones and the local oracle sources, the signing files, the bench job signing key, the deny lists and Archon's environment files (see [Read denials](#3-read-denials) under What a run does).
- A probe through an Archon 0.18 agent node on macOS found Read, Grep, Glob, the shell (also through an interpreter) and a symbolic link in the checkout into a denied folder all blocked, and the agent unable to edit, move or delete the settings file (not repeated on 0.19).
- Not verified: Linux.
- The rules reach no artifact, so the prompts never name a path.
- The oracle desk's own agent reads the oracle by design and loads no settings.
- The outbound filter still blocks deny-listed content in anything that would leave the machine: keep vendor tool names and other identifying terms in the deny list.

## Several oracles

A shared kit must stay correct for every radio family that uses it, so its policy lists one oracle per family under `oracles`:

```json
"oracles": [
  {"id": "family-a", "source_env": "KIT_ORACLE_A", "fixtures": ["conformance/oracle/family-a/**"],
   "checks": [{"id": "conformance-a", "argv": ["..."]}]},
  {"id": "family-b", "source_env": "KIT_ORACLE_B", "fixtures": ["conformance/oracle/family-b/**"],
   "checks": [{"id": "conformance-b", "argv": ["..."]}], "deny_list_env": ["KIT_DENY_B"]}
]
```

- The question agent tags each question with its oracle. One `rcf-oracle` child runs per oracle with questions, in parallel, and sees only that oracle and its own questions.
- Every deny list applies everywhere: one family's terms are blocked in the other family's answers, in diffs and in PR text.
- The parent accepts an answer only from the child of the oracle that was asked. A failed child leaves its questions unanswered.
- Every round runs every oracle's checks. Shared code that breaks one family never becomes ready.
- A requirement verifies with `oracle` (all oracles' checks) or `oracle:<id>` (one oracle's checks).
- Each oracle's fixtures must be protected paths; their digests are checked together.
- An oracle without `source_env` has fixtures and checks but no oracle desk.

The single-oracle form (`oracle`, `oracle_checks`, `oracle_fixtures`) is the same as one oracle with the id `default`.

## Physical radio

The hard reverse-engineering work happens in the oracle repositories. The factory uses the real radio only to confirm a change that already passed everything else, and only with the operator at the bench.

- **Agents never touch a device.** The implementer and QA run in a sandbox that denies every serial and USB device. No agent can send a command to the radio. The sandbox lets them listen on localhost, for test servers such as a browser test runner. Outbound traffic stays limited to the listed package and source domains.
- **Fixed commands only.** The radio checks are argv commands in the project policy (for example a read into a local file), and the policy protects them: the descriptor `.archon/factory.json` is protected by default, the old policy file only when the project lists it in `protected_paths`. List it there. A running order always uses the policy frozen at its start, so a change to the file takes effect only after the owner merges it.
- **Planned at the specification.** A requirement verifies with `radio:<check id>` only when the real radio is needed. Every such specification needs the owner's approval; the review shows the setup, each check in order, whether it writes, and the operator's steps.
- **Validated first.** The rounds must have passed every project check, every oracle check (a radio policy requires oracle checks), unchanged oracle fixtures and independent QA at the exact commit. The gate checks this again before any radio command runs.
- **Operator session.** After the rounds the run pauses with an [ask](#ask-format): the candidate and each check, read only or writing. The setup and the operator's steps are its full detail, `radio-session.md`, posted on the issue for a product project. The operator reads them before connecting the radio. The operator approves when the radio is connected and they are present; the run can wait as long as needed. Rejecting ends the radio stage without touching the radio.
- **One port.** Each radio command runs under a sandbox that opens only the radio's port (from the machine variable named by `port_env`: `/dev/cu.*` or `/dev/tty.*` on macOS, both names opened; `/dev/ttyUSB*`, `/dev/ttyACM*` or `/dev/serial/by-id/*` on Linux, the link and its device opened); every other device stays denied.
  - One run at a time per radio, machine-wide; the lock follows the physical port, whatever name points to it.
- **Checked before the operator is asked.** The specification gate checks that the port variable of each radio the order verifies with (`radio:<check>`) holds a serial device path.
  - A missing one stops the run before any code is written and goes to the owner.
  - An order without a radio check runs without any port variable.
  - Before the session, `radio-plan` checks it again and checks that the target has not advanced since the last round; otherwise the operator is not asked and the run escalates (continue with a new run from its branch).
- **A transfer is never cut off.** Each radio command runs in its own session and holds the radio's lock with the gate. When the run is cancelled during a transfer, the running check finishes first, with the lock held; then the run stops as cancelled and runs no further check. The locks are taken before the session is recorded, so a session that could not get its lock can be tried again.
- **One session per run.** The checks run in order and stop at the first failure. A failure escalates to the owner with its log; a fix is a new run from the run's branch, with its own session.
- **Several radios.** A project with more than one radio lists them under `radios`, each with its own port variable, setup and checks. One session covers every radio the order needs: the full detail holds each radio's setup and steps, and each radio's checks run with only that radio's port open, under that radio's own lock. A missing radio blocks the session before any check runs.
- **Radio data stays local.** Outputs go to the run's local artifacts (`{out}`); the PR shows only pass or fail.
- **A radio on the bench host.** A radio with `host_env` and `checkouts_env` is on another machine. The gate takes the bench lock, brings exactly the validated commit to the project's clone there over SSH, runs each check there under `bwrap` with only the port bound, and copies the logs and outputs back. A bench host without `bwrap` fails closed. See [Remote radio checks](bench.md#remote-radio-checks-in-rcf-deliver).

```json
"radio": {
  "port_env": "PROJECT_RADIO_PORT",
  "setup": "Connect the radio by USB, power it on, leave the menu closed.",
  "lock_wait_seconds": 1800,
  "checks": [
    {"id": "radio-read", "argv": ["tool", "read", "--port", "{port}", "-o", "{out}/image.bin"],
     "timeout_seconds": 900, "writes": false, "operator": "Start the transfer on the radio when the tool waits."}
  ]
}
```

Radios and vendor software on another machine: see [Bench: remote radio host and VM agent](bench.md).

## Ask format

Archon's Console shows an ask's text as one plain paragraph: it keeps no line breaks and renders no markdown. `.shared/ask.py` owns the format of an ask. Every ask a person answers in the Console uses it, and each wait shows the ask its gate built, nothing else:

| Workflow | Ask | Full detail |
|---|---|---|
| rcf-deliver | Specification review | `00-specification.md`, posted |
| rcf-deliver | Path review (paths outside the scope, a blocked implementer, kept review findings) | `rounds/<n>/path-review.md`, posted |
| rcf-deliver | Radio session | `radio-session.md`, posted |
| rcf-bench | Batch approval | `batch.txt`, never posted |
| rcf-analyze | Batch approval of a loop | `loops/<n>/bench/batch.txt`, never posted |
| rcf-analyze | Review end (kept findings, or a ui-workflow result) | `review/report.md` or `ui/report.md`, never posted |

"Posted" follows the rule under **Full detail** below. The bench batch and the analysis reports stay in the run's artifacts: the ask names their path, and nothing makes a second copy. rcf-triage, rcf-refresh, rcf-land-queue and rcf-oracle create no Console ask; their issue and PR comments are plain sentences or ask nobody to decide.

- **Plain text.** Plain sentences, no markdown and no tables. Line markers, backticks, emphasis and table bars are removed, and a markdown link becomes `text (url)`. An unmatched `](` becomes `] (`. When emphasis would form across two parts of the ask, its opening marker is removed. Globs such as `src/**` stay as they are.
- **Order.** What is decided (fixed sentences: the decision and how to answer); the summary; why a person is needed (the reasons); the decisions as numbered sentences, `1) ... 2) ...`; the counted list (the requirements); the extras (affected and always-affected paths, trailers, companions); and last `Full detail: <link or path>`.
- **Limit.** At most 1500 characters, the ending included.
- **Shortening.** When the text is longer, it is shortened one step at a time until it fits:
  1. The extras are dropped.
  2. Each reason is shortened to its head, the text before its first `: ` or ` (`.
  3. The counted list becomes its count, for example `31 requirements.`
  4. Whole sentences are dropped from the end: first the summary, then the reasons, then the decisions (the text then says how many more are in the full detail), then the decided part down to its first sentence. What is decided and the numbered decisions go last.
- **Last resort.** If the first decided sentence alone is still too long, it is cut at a word boundary and ends in `...`. This is the only cut inside a sentence. Nothing is cut inside a word, and the `Full detail:` ending is always kept.
- **Full detail.** The full text is posted as one comment on the issue that started the run when the project's profile is `product` or `pack`, the run has an issue and the outbound leak filter finds nothing in the whole comment. The ask then ends with the comment's link. Otherwise nothing is posted and the ask names the run artifact by its path relative to the run's artifacts, for example `run artifact 00-specification.md`: for an oracle project, for an old policy file (it names no profile), for a run without an issue, for a failed post, and when the leak filter withholds the comment. A withheld comment adds a sentence to the ask with the filter's reason codes, never the matched text. A gate posts each full detail once per artifact and text, with its header (run state `ask_detail`): a gate that runs again, and a path review that asks again after a refused text, reuse the comment, while a specification rework or a new round posts a new one.

## Issue intake and triage

### Issue intake

- `rcf-deliver`, `rcf-bench` and `rcf-analyze` take an optional input `issue`.
- A gate before the first agent reads that issue with `gh`, checks it and passes its title and body to the agents as the request; the agents never read the tracker.
- A run from an issue comments on it at its start, before each approval and at its end, from fixed templates through `issue_comment`; a failed comment never stops the run. A product project's specification review also posts the full specification there ([Ask format](#ask-format)).
- A delivery PR body gets `Fixes #<n>` from the number the gate recorded.
- `.pack/pack.yaml` declares the recommended label bindings.

### Triage

- `rcf-triage` (entrypoint `rcf-triage`) routes one issue with the label `factory:triage`.
- The intake gate reads the issue, a read-only agent proposes a route (`deliver`, `bench`, `analyze` or `owner`), a reason code and the paths the change would touch, and the route gate keeps the route only when the repository's policy on its target branch allows it and no proposed path overlaps its `protected_paths`.
- A failed agent ends the run failed with the owner comment.
- The gate's route is the run's outcome (`returns.outcome`).
- The pack's run-ended bindings start `rcf-deliver`, `rcf-bench` or `rcf-analyze` on the same issue; `owner` starts nothing.
- The issue gets one comment with the route and the fixed text of the reason code.
- Those workflows accept `factory:triage` in place of their own label.
- See [Issue intake](intake.md).

## Analysis in an oracle repository

`rcf-analyze` (entrypoint `rcf-analyze`) runs the reverse-engineering loop of an oracle repository for one question.

**Material and loops**

- A gate hashes the vendor material in the data folder into a manifest; agents never fetch anything.
- A read-only survey agent reads what the repository knows.
- In each loop a static lane (rea-container over MCP, attached to that one node, no network, the data folder read-only) and a compare lane propose typed hypotheses with the property names and grades of `rcf-oracle`; the `verify` gate checks them against the format and the manifest, downgrades a grade whose policy rule the evidence misses, and runs the repository's checks on the real files and its coverage check.

**Bench sessions**

- When an open question is bench work (kind `capture` or `bench_change`), an agent plans a bench batch for it in the rcf-bench plan format, the owner approves it once, and the next loop runs it with rcf-bench's gates (same lock, approval record and job protocol) and takes the verified outputs into the data folder.
- A VM step may name [input files](bench.md#inputs) from the data folder or the repository: after the owner approved them by hash, they go unfiltered to the bench host and the VM, at most 5 files and 20 MiB. The run removes the job folder on the bench host; the VM agent removes its own copies, which no gate can check.
- When the batch uses `{checkout}`, the repository at the session's commit, with its history, goes to the project's clone on the bench host ([Checkout](bench.md#checkout)).
- The run writes what stays open to `open-questions.json`: `capture` and `bench_change` entries are work at the radio, the others desk work.

**Result and publication**

- Before the result agent writes, a gate fetches the target branch and fast-forwards the run's branch to it (only a branch without commits of its own; never a rebase).
- Agents that did not write the result review it against the hypotheses; kept blocking findings send it back once, and then to the owner ([Review](analyze.md#review)).
- A gate commits the docs and one data-free test on the run's branch with the automation identity, only when every check passes with the change.
- With the analyze key `publication: "local"` (the default) nothing is pushed.
- With `"pull-request"` the `publish` gate pushes the signed commit without force and opens a draft PR, after the [outbound allowlist](analyze.md#outbound-allowlist) built its title and body from fixed templates, states, counts and observation IDs, and after the outbound leak filter, and only when the target has not moved since the fast-forward; an open result PR or a live run that holds the repository's lock (`rcf/analyze-lock`) stops preflight.
- With `lock: "topic"` a gate after the survey excludes only the live runs and open result PRs of an overlapping scope or the same question.
- See [Analysis](analyze.md).

## Devices

### Gate commands

- Gate commands (checks, oracle checks, QA tests, `qa_setup`) run without device access.
- Each runs in its own session.
- When Archon ends a gate (cancel, abandon, node timeout), the gate first ends the running command and its process group.
- A radio command is the exception: it keeps running.

**Per platform**

- On macOS, `sandbox-exec` with a profile that denies `/dev/cu.*`, `/dev/tty.*`, `/dev/usb*`, `/dev/hid*` and `/dev/bpf*`.
- On Linux, bubblewrap mounts the host filesystem without device nodes and gives the command an empty `/dev` (`null`, `zero`, `random`, `tty`, `pts`, `shm`), so no serial, USB or HID device exists for it.

**Browsers**

- Firefox cannot set up its own sandbox inside `sandbox-exec`, so on macOS a command under the gate's sandbox gets `MOZ_DISABLE_CONTENT_SANDBOX`, `MOZ_DISABLE_GMP_SANDBOX`, `MOZ_DISABLE_RDD_SANDBOX`, `MOZ_DISABLE_SOCKET_PROCESS_SANDBOX`, `MOZ_DISABLE_UTILITY_SANDBOX` and `MOZ_DISABLE_GPU_SANDBOX` set to `1`; the gate's own sandbox stays.
- Chrome cannot either, and it has no such variable on macOS: only its `--no-sandbox` switch turns its sandbox off.
- So the command also gets `RCF_NESTED_SANDBOX=1`, and a project test that starts a Chromium-based browser passes `--no-sandbox` when that variable is set.
- Firefox reads `profiles.ini` in the account's Firefox folder (`~/Library/Application Support/Firefox`) at start, also with `-profile`. Under a server that launchd started, macOS privacy protection can block that read, and Firefox then exits with `Could not find profile folder`. The macOS log names the app, not the file: the link to `profiles.ini` is inferred.
- So on macOS the gate's sandbox denies `file-read*` on that whole folder, and Firefox starts as if there were no personal profile. The devices and the factory's secrets stay denied.
- Limit: the test simulates the block with a sandbox rule. If macOS checks privacy protection before the sandbox rule, this rule does not help. Full Disk Access or a broader exception is not the remedy.
- Gate-run commands (`checks`, `oracle_checks`, `generate`, `qa_setup`, local radio checks, the implementer's `run_check`, and the checks of rcf-refresh and rcf-analyze; radio checks on a bench host are unchanged) also start at a lower CPU priority: `nice -n <check_niceness>` (default 10) runs inside the isolation prefix, so a parallel build cannot starve the machine. No I/O throttling by default (`taskpolicy -b` or `ionice -c3` would make timeouts likelier). Every such command gets `RCF_GATE_CHECK=1` on every platform; the optional `check_jobs` also sets `RCF_CHECK_JOBS`, `CARGO_BUILD_JOBS`, `RUST_TEST_THREADS`, `MAKEFLAGS=-j<n>` and `PYTEST_XDIST_AUTO_NUM_WORKERS`. See [policy](policy.md).

**Without a sandbox**

- Where neither works (another platform, no `bwrap`, user namespaces disabled), preflight refuses to run, because the sandbox also hides the secrets of the factory (see [Secrets of the factory](#secrets-of-the-factory)).
- `allow_device_access: true` turns off only the device denial, and only where a sandbox exists.

### Secrets of the factory

- Commands that the implementer wrote or influences (checks, oracle checks, `generate` commands, QA tests, `qa_setup`, the project's commit hooks during the gate's commit, radio checks) run without these environment variables: `FACTORY_SIGNING_CONFIG`, `FACTORY_BENCH_JOB_KEY`, `FACTORY_GH_TOKEN`, the GitHub App's `GITHUB_APP_PRIVATE_KEY`, `GITHUB_APP_PRIVATE_KEY_PATH`, `ARCHON_GITHUB_APP_REPO`, `ARCHON_GIT_CREDENTIAL` and `ARCHON_GIT_CREDENTIAL_PORT`, every deny-list variable, every oracle source and oracle runner variable, every radio port variable (a radio check keeps its own), every bench variable the policy names (`bench` and a radio's `host_env` and `checkouts_env`), and the credentials `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`, `GITHUB_ENTERPRISE_TOKEN`, `SSH_AUTH_SOCK` and `ANTHROPIC_API_KEY`.
- `PATH`, `HOME`, `LANG` and the rest stay, because builds need them.
- The same sandbox also denies them read access to the folder of the automation private key (only the key file when that folder is the home directory or `/`), the identity file, the bench job signing key, the App's key file, and each file that a deny-list variable names.
- Network access stays as it is.
- This applies also with `allow_device_access: true`: the sandbox then denies only these reads (on macOS also the account's [Firefox folder](#gate-commands)), and preflight stops where no sandbox exists (macOS `sandbox-exec`, Linux `bwrap`).

### Forge credentials

- `FACTORY_GH_TOKEN` holds the token of the automation account.
- When it is set and not empty, every `gh` call and every git command to the target's remote uses it and nothing else, through one helper in `.shared/rcf.py` (`forge_execute`): a `gh` call gets `GH_TOKEN=<token>` in its own environment, and `GITHUB_TOKEN`, the enterprise tokens and `SSH_AUTH_SOCK` are removed from it.
- A git command that talks to the target's remote (`push`, `fetch`, `ls-remote`) runs with every configured credential helper reset for that one command, also the helpers scoped to a host, and one helper that answers from the command's environment.
- `GIT_SSH_COMMAND=false` makes an SSH remote fail instead of using the machine's key.
- The token is in no argument, no config file and no file on disk.
- One rule covers writes and reads: the gate's fetches of the target use the token too, because a private repository needs a credential to fetch.
- A refused call fails as it does without the token; there is no retry with another credential.
- The remote must be an HTTPS URL; with the token set, preflight, `publish` and the refresh report any other remote as a problem and push nothing.
- Preflight reads the token's login once (`gh api user`), records only the login as `forge_login` in `preflight.json`, and reports a failing call as a problem.
- Without the variable, `forge_login` is `null`, `gh` and git use the machine's own credential, and [typed forge calls](#forge-credentials) use the credential of Archon's forge; the two accounts are not compared. The note says so.
- The gate masks the token's value in the output of every command it stores or raises.
- Out of scope in token mode: the oracle repository's clone and fetch (it is another repository with its own source variable). App mode gives it a scoped read token (below).

**App mode** (GitHub App settings and no `FACTORY_GH_TOKEN`)

- `GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY_PATH` or `GITHUB_APP_PRIVATE_KEY` select it, the same functions branch on it (`forge_mode`), and token mode runs the code it ran before. With both kinds of settings, preflight stops and `forge_execute` raises.
- The App is the one `archon serve` loads from `~/.archon/.env`; a project's `.archon/.env` App is not supported. Archon 0.19 gives a run a loopback credential source (`ARCHON_GIT_CREDENTIAL_PORT`) and a per-run secret (`ARCHON_GIT_CREDENTIAL`); the helper refuses a request without both. A run that a CLI process executes has neither in App mode, so it stops: there is no fallback credential. That covers `archon workflow run`, timers (`archon trigger fire`) and the wake watcher. Runs that need GitHub start through `archon serve` ([setup](setup.md#machine-setup), step 6).
- Before each `gh` call the gate asks Archon's credential helper (`~/.archon/bin/git-credential-archon`) for a token of the run's repository (`ARCHON_GITHUB_APP_REPO`) and gives it to that call only, with Archon's `gh` shim off the `PATH`. It keeps no token, so a call late in a node gets a valid one. No token is a failed call and `gh` does not run.
- git commands that talk to the remote reset every other credential helper and use Archon's helper by repository path; they need the run's credential source and secret, which `gh` never gets. The remote must be an HTTPS URL on `github.com`.
- The expected login is `<slug>[bot]` (`GITHUB_APP_SLUG`, which must be set). The gate reads the helper token's login through GraphQL (`viewer`), because an installation token cannot read `/user`, and records it as `forge_login`. Typed calls take the same token through Archon's refresh path; the gate checks Archon's conditions (`selectCredential`: `ARCHON_GIT_CREDENTIAL_PORT`, `ARCHON_GITHUB_APP_REPO`, a `ghs_` `GH_TOKEN`, `ARCHON_GITHUB_APP_URL` on github.com, the run's repository) and the login before every typed call, and writes nothing when one fails.
- An oracle source given as a repository reference (`owner/repo` or an `https://github.com` URL) is fetched with a token the gate mints with the App's key (a JWT through `openssl`, then the installation token API) for that one repository with `contents: read`; a wider grant is refused. Only repositories that an oracle `source_env` variable of the policy names get one; any other stops the run with a reason naming that setting. Seeds and data folders are local and need no token.
- Archon gives every node the installation token, the run's credential source and secret, and the App settings. Commands the gate runs do not get them (see [Secrets of the factory](#secrets-of-the-factory)), and the agents' settings blank `GH_TOKEN`, `GITHUB_TOKEN`, `ARCHON_GIT_CREDENTIAL`, `ARCHON_GIT_CREDENTIAL_PORT`, `ARCHON_GITHUB_APP_REPO` and the App key variables.
- A tool outside a run (`tools/rcf_ready.py`, `tools/rcf_refresh.py`) gets no token from Archon. In App mode it mints one with the App's key for exactly the project's repository, with only the permissions it needs (a `PERMISSIONS` constant in the tool; a wider grant is refused), keeps it out of `os.environ`, and uses it for its gh, git and `archon forge` calls. For `archon forge` the token goes in the call's `GH_TOKEN` with `ARCHON_RUN_GITHUB_IDENTITY=1`, so a token in `~/.archon/.env` cannot replace it.
- Commit signing does not change: `FACTORY_SIGNING_CONFIG` signs every commit.

**Typed forge calls**

- The gate opens, reads by head branch, drafts, marks ready and comments on its own PRs with `archon forge` (`pr.create`, `pr.view`, `pr.draft`, `pr.ready`, `comment.upsert`), through `forge_call` in `.shared/rcf.py`.
- These calls use the credential of the machine's Archon forge config (`forge.hosts.<host>.token_env` in `~/.archon/config.yaml`), not `GH_TOKEN`. Without a `token_env` there, the forge plugin finds a credential itself ([setup](setup.md#machine-setup), step 7).
- With `FACTORY_GH_TOKEN` set, each gate process reads the forge's account (`actor.self`) before its first typed call and stops when it is not the token's account. Nothing is written then.
- In App mode the account is the helper token's, read through GraphQL, and must be `<slug>[bot]`; `actor.self` is not called, because an installation token cannot read the user endpoint.
- Without the variable there is no account to compare with: the gate records the forge's account and goes on.
- The repository is the run's (`ARCHON_RUN_REPOSITORY`, as the engine's `repository()` reads it), or the push remote's outside a run; the two must name the same repository.
- The `gh` calls that list PRs, create the label or read the branch rules name that repository too, so `gh` does not pick another remote of the checkout. When it cannot be decided, the call is not made. The issue calls of intake still use `gh`'s repository.
- A typed call that fails, or whose answer cannot be read, fails the step or is recorded as its error. There is no retry and no fallback to `gh`.
- Text goes through the leak filter before any call that carries it; the request travels in a private temporary file, not in the arguments.

**Calls that stay on `gh`**

- Lists of open PRs (stacking, the ready paths, the refresh, the analysis lock): the typed operations list by one label, return only the newest, or ask a search index.
- The read of one PR with its checks, mergeable state and labels: `pr.view` has none of them.
- The branch rules (merge queue): there is no operation.
- The `factory:conflict` label, the issue calls of [intake](intake.md), `gh auth status`, the token's login and `tools/rcf_labels.py`.

### The gate's commit

- The gate's own git commands keep the full environment.
- They need the key.
- The gate's commit therefore has two steps: git commits without a signature, and the project's hooks run in that step under the sandbox.
- Then the gate signs the commit in place (`commit --amend`, no hooks).
- A failed signature resets the commit.
- The hooks of the gate's commit get `RCF_DIFF_FILTERED=1`: the leak filter has already checked every change the implementer made against the deny lists, and the rest of the commit is content of the target branch.
- A project hook that checks a deny list and finds it empty skips that check when this variable is set, and fails as before when it is not.

### Agent shells

Agent shells run in the Claude sandbox with the same device paths denied, and network access limited to package registries and GitHub.

**`run_check`**

- Some project tools cannot work there: pnpm, for example, locks a folder in `/tmp` named after the user ID, and the sandbox accepts only that exact path, which the pack cannot name.
- The implementers therefore have a `run_check` tool (an Archon node tool, `mcp__archon__run_check`).
- It runs one of the policy's `checks` by id on the checkout as it is, through the gate: without device access and without the factory's secrets, like the checkpoint's checks.
- It runs no oracle check, `generate` command or radio command.
- Each call writes its log to `rounds/<n>/agent-checks/`.
- Like the checkpoint, it then undoes what the check left (`cleaned` in the result); a file that the implementer had already changed stays as it is.
- The result only informs the implementer; the checkpoint runs every check again and decides.
- Node tools need Archon 0.15 or newer.

**Verified and caches**

- A live probe confirmed that `cat` and Python `open` on `/dev/cu.*` fail with "Operation not permitted".
- On Linux the Claude sandbox always gives agents an empty `/dev`.
- Tool caches are writable at their macOS and Linux locations; a cache folder that does not exist when the run starts is not writable on Linux, so create it once outside the run (for example by one local build).

## No leftover worktrees

- v2 creates no worktrees of its own. QA works in the run's checkout under `.factory-qa/`, and the gate deletes that directory after each QA run and again in `finish`.
- One implementer means no child worktrees. The run's worktree becomes the PR branch. After the merge, `archon isolation cleanup --merged` (or the bundled `archon-worktree-cleanup`) removes it.
- A cancelled run skips `finish`. Abandon it with `archon workflow abandon --run <run>`, which removes its worktree and keeps its branch.
- Preflight refuses to start above `max_worktrees` or below `min_free_gb`.

### `tools/rcf_ready.py`

- In App mode, set the App settings in the shell or in `~/.archon/.env`, the shell winning per name ([setup](setup.md#machine-setup)); the tool mints a token for exactly the project's repository with `pull_requests: write`, `checks: read` and `statuses: read`.
- `tools/rcf_ready.py <project>` lists the project's open factory draft PRs with base `target_branch` that pass the ready rule (see [Publish](#10-publish)), and says why each other draft stays a draft; with `--apply` it marks the green ones ready.
- It uses the same rule as preflight and merges nothing.
- It reads `FACTORY_GH_TOKEN` from the shell, else from `~/.archon/.env`, and follows the same rule as the gate. It refuses when the token and App settings are both set (naming the file only if it supplied one of them), and refuses an existing `~/.archon/.env` it cannot read or decode.
- It needs `gh`, `archon` and [Archon's forge config](setup.md#machine-setup) (setup step 7), without `--apply` too.

### `tools/rcf_sweep.py`

- `tools/rcf_sweep.py <project>` lists the worktrees that Archon created for runs that are no longer live.
- A failed run counts as live, because `archon workflow resume` can continue it.
- With `--apply` it saves unpushed commits in a bundle, changes in a binary-safe diff, and untracked and ignored files in archives (it never overwrites an earlier salvage file), then removes those worktrees.
- It keeps every worktree that Archon does not list or that is outside Archon's workspaces directory, so a worktree you made by hand stays.
- `--apply` refuses when Archon cannot report its worktrees or its live runs.
- The tool acts on that one project only.
- `archon isolation cleanup` and `archon isolation complete` act on every registered project.

### What the pack keeps

- The pack keeps two things on purpose.
- A run's local branch stays, so a later run can continue from it; `archon isolation complete --branch <branch>` removes the worktree and the local branch and keeps the remote branch.
  - For a [run started through the API](setup.md#start-a-run-through-the-api), give `archon isolation complete` the branch that Archon cut (`archon/task-web-worker-<n>`, shown by `archon isolation list`). That command and `archon isolation cleanup --merged` keep the run branch: delete it with `git branch -D archon/task-<workflow>-<id>` when you no longer need it.
- No code deletes the `rcf/orders/*` state documents; remove one with `archon state delete <name>`.

## Refresh of open PRs

A result PR of `rcf-deliver` or `rcf-analyze` falls behind its target as soon as another PR merges.
`rcf-refresh` (one gate, no agent; `.shared/refresh.py`) merges the target into it.
This is the only step that merges a target into another PR: preflight never does.
A project opts in with the policy key `refresh_prs: true` on its target branch.

### Trigger

- `packs/radio-cps-refresh/.pack/pack.yaml` recommends two bindings, registered together where `refresh_prs` is true (`archon pack bindings radio-cps-refresh --repo … --apply`, [intake](intake.md#setup-for-a-target-repository)).
- `refresh-after-merge` starts when a PR of the repository merges; it needs a source that `archon serve` (or, in token mode, the wake watcher) observes.
- `refresh-schedule` starts every 30 minutes, in token mode only: in App mode a timer's run has no credential source, so do not install its timer ([setup](setup.md#machine-setup), step 6).
- Both share the resource `refresh`, so Archon runs one of their refreshes per repository at a time.
- A project that set `refresh_prs: true` while preflight did the refresh must register a binding: until then nothing refreshes its PRs.

### Which PRs

An open PR, draft or ready, on a factory run branch (`archon/task-rcf-deliver-` or `archon/task-rcf-analyze-`), not from a fork, with base `target_branch`, whose head does not contain the target (git ancestry, not GitHub's state). The refresh leaves alone:

- a branch with a commit of its own (not in the target) that lacks a good signature of the automation key. A commit by hand, also a hand-made merge, hands the branch to its author;
- a branch that a live run (running, pending, paused or failed) of this clone has checked out. When Archon cannot list its runs, nothing is pushed;
- a PR with the label `factory:conflict`.

Before the first PR, the gate checks the automation identity as preflight does, with a test signature, and, when it applies, the [forge's account](#forge-credentials), before any label, push or comment. An identity that fails is an error, so it never reads as a foreign branch.

### Merge, check, push

- The merge is computed without a checkout, with the target's `.gitattributes`, committed with the automation identity (`FACTORY_SIGNING_CONFIG`) and verified.
- The checks come from the policy at the target commit that is merged in: `checks` for a delivery PR; `analyze.checks` and `analyze.coverage`, with the data folder variable, for an analysis PR.
- Oracle checks, `generate`, QA and radio commands do not run, and neither do commit hooks.
- The checks run on the merge commit in a temporary shared clone outside every project, with the device isolation and without the factory's secrets ([Devices](#devices)); the clone is removed.
- Only a clean merge whose checks all pass is pushed, never with force. Before the push, the gate checks again that the branch has not moved or been deleted and that no run took it.
- A ready delivery PR goes back to draft first, because the push starts its checks again. A ready analysis PR stays ready: only its own run's `ready` node marks one, and that node does not run again.
- After the last PR, the refresh waits for the checks of the PRs it put back to draft and pushed: it reads them every 30 seconds, all under one deadline of at most `ci_wait_seconds` that never passes the node's time. It applies the [ready rule](#ready-rule) to the pushed commit and marks a green PR ready (`readied`). A red, conflicting, labelled or unfinished PR, or one whose head moved, stays a draft, and `waiting` records its state and reason codes.
- A failure to change the draft state is recorded (`draft_errors`) and never blocks the push or fails the run.
- With a GitHub merge queue on `target_branch`, a PR whose merge is clean is left to the queue when GitHub reports it mergeable. When GitHub reports a conflict that the target's merge drivers resolve, the refresh merges, checks and pushes it as without a queue. While GitHub has not computed mergeability (`mergeable-unknown`) or gives no value the refresh can read (`unreadable-mergeable`), the PR is skipped and read again next run. The factory never enqueues or merges a PR.

### When a person must step in

- A conflict or a failed check pushes nothing. A check that times out or cannot run counts as failed.
- The PR gets the label `factory:conflict` (created when the repository lacks it) and one comment from a fixed template: the conflicting paths, or the ids of the failed checks. The comment is marked with the target commit, so a repeated post for that commit updates it.
- The leak filter checks each name; a flagged one is withheld, never redacted. Check output stays on the machine, in the run's artifacts.
- Remove the label to hand the PR back to the refresh and to the ready rule. Until then a draft stays a draft.
- A check that already fails on the target labels every PR that is refreshed.

### Result

- The run records `refresh.json`. The node's output counts the PRs that were refreshed, marked ready again (`readied`) and left a draft after the wait (`waiting`), among others.
- An error (for example a push that was refused, an identity that fails or a policy whose checks are invalid) fails the run; a label, a skipped PR, the merge queue or a held lock does not.
- A PR whose checks may not fit into the node's time is left for the next refresh.
- `FACTORY_GH_TOKEN` is used and the forge's account is checked as everywhere ([Forge credentials](#forge-credentials)).

Mark the project's decision log `merge=union` in its `.gitattributes` (for example `SPEC.notes.md merge=union`), so that lines that runs append to it merge without a conflict.

### `tools/rcf_refresh.py`

- In App mode, set the App settings in the shell or in `~/.archon/.env`, the shell winning per name ([setup](setup.md#machine-setup)); the tool mints a token for exactly the project's repository with `contents`, `workflows`, `pull_requests` and `issues` write, and `checks` and `statuses` read.
- `tools/rcf_refresh.py <project>` runs the same refresh on demand, also without `refresh_prs`. Without `--apply` it lists what would happen and runs no check. With `--apply` it waits for the checks of the PRs it put back to draft, as the workflow does.
- It needs `gh`, `archon` and [Archon's forge config](setup.md#machine-setup) (setup step 7), without `--apply` too.
- It reads `FACTORY_SIGNING_CONFIG` and `FACTORY_GH_TOKEN` from the shell, else from `~/.archon/.env` (the shell wins per name). It reads every deny-list variable the policy names (`deny_list_env`, also an oracle's own) and, for analysis PRs, the data folder variable from the shell's environment only. Without the deny-list variables, the comment on a PR names no file or check.
- Give it the checkout that the project's runs start from. The live-run skip sees only that clone's worktrees, and its lock is per clone: a second refresh on the same clone does nothing, one on another clone runs beside it.

## Layout

The repository root is the plugin root.

```text
archon-plugin.json      manifest: entrypoints rcf-deliver, rcf-oracle, rcf-bench, rcf-analyze, rcf-triage, rcf-land-queue and rcf-item-title (the workflow names)
how-it-works.md         the Console's map and How it works page: the stations (one per workflow in the pack's flow), words and exit
assets/how-it-works.svg the picture at the top of README.md
.shared/metric-views.json the Console's metric cards, over the metrics the gates record (rcf.py METRICS; rcf.runs counts the runs of rcf-triage, rcf-deliver, rcf-bench and rcf-analyze by workflow and outcome); the refresh pack keeps its own
.shared/rcf.py          every gate of rcf-deliver and rcf-oracle; hands bench_* actions to bench_gates.py, analyze_* to analyze_gates.py
.shared/leakguard.py    leak filter
.shared/bench.py        bench rules: bench policy, batch plan, job files, output check
.shared/remote.py       SSH to the bench host: commands, files, fetch, bench lock and queue
.shared/bench_gates.py  every gate of rcf-bench
.shared/intake.py       intake gate: the request from the run's message or from a labelled issue, and the fixed comments back on it
.shared/triage.py       every gate of rcf-triage: the routes the policy allows, the route gate, the classifier-failure check and the table of reason texts
.shared/refresh.py      the gate of rcf-refresh: keeps open factory PRs current with a signed merge of the target
.shared/land_queue.py   the gate of rcf-land-queue: the merge queue step's land rules, enqueue and dequeue
.pack/pack.yaml         recommended trigger bindings: a label starts a workflow; rcf-triage's outcome starts the next one; rcf-land-queue has none (tools/factory_bindings.py writes its run-ended trigger where merge_queue is on); the Software Factory's labels and new issues start rcf-item-title (bound only on Software Factory repositories); (the refresh bindings are in packs/radio-cps-refresh/.pack/pack.yaml)
.shared/analyze.py      analysis rules: analyze policy, hypothesis format, grading, data folder manifest, open questions, result rules
.shared/analyze_gates.py every gate of rcf-analyze; runs rcf-bench's gates for its bench sessions
rcf-deliver/            entrypoint "rcf-deliver": one change, end to end
rcf-oracle/             entrypoint "rcf-oracle": oracle desk (child run, one per oracle)
rcf-bench/              entrypoint "rcf-bench": one approved batch of bench work in an oracle repository
rcf-analyze/            entrypoint "rcf-analyze": one analysis question in an oracle repository
rcf-triage/             entrypoint "rcf-triage": routes an issue with the label factory:triage to one of the three workflows above, or to the owner
rcf-land-queue/         entrypoint "rcf-land-queue": the merge queue step, puts an allowed factory PR into the merge queue as the App
rcf-item-title/         entrypoint "rcf-item-title": sets the title of a Software Factory item (docs/profiles.md, "Item titles")
packs/radio-cps-refresh/ the refresh pack, with its own .shared copy and bindings (a binding names only its own pack's entrypoints)
  rcf-refresh/          entrypoint "rcf-refresh": merges the target into the open factory PRs that are behind it
  how-it-works.md       the refresh pack's map and How it works page
tools/ci.sh             the checks of AGENTS.md "Before you commit"; CI runs it on every PR and in the merge queue
tools/rcf_release.py    link this checkout or a signed tag (development, private repository)
tools/rcf_sweep.py      remove one project's leftover run worktrees, after saving their work
tools/rcf_ready.py      mark one project's draft PRs ready when their checks passed and they have no conflict
tools/rcf_refresh.py    merge the target into one project's open factory PRs, with rcf-refresh's rules
tools/rcf_labels.py     create or recolour the shared issue label palette in one repository (docs/labels.md)
tests/                  gate, filter, contract and tool tests
```

## Project policy: `.archon/radio-cps-factory.json`

Preflight refuses a key that the policy table does not name, and a value of the wrong type.
The table, with the `bench` and `analyze` keys, is in [Project policy reference](policy.md#project-policy-archonradio-cps-factoryjson).

## Where each rule comes from

- **The pack's profile** (`profiles/<kind>/rcf.json`) holds the defaults of a kind of project. A run reads it from the pack copy the run froze at its start, so a profile change reaches only runs that start later.
- **The project's descriptor** (`.archon/factory.json`) holds the project's own values; a key in both wins over the profile. A run reads it from the target branch, never from its checkout, so an old branch cannot bring weaker rules.
- **One reader.** `rcf.load_policy` returns the merged policy and its source: the digest of the descriptor, of the profile and of the merged policy. Preflight records all three. Evidence binds to the merged digest, so a profile change makes older evidence stale. Agents read the merged policy from `$ARTIFACTS_DIR/policy.json`.
- **Two sources stop the run** (`policy_two_sources`): a checkout with both `.archon/factory.json` and the old `.archon/radio-cps-factory.json`. With only the old file, the policy is that file, as before.
- **The leak filter** runs over the descriptor and the profile before the descriptor is read further (`descriptor_leak`, reason codes only), and the schema refuses a path, a repository reference or a URL as a value.
- **The Software Factory's rules** (`profiles/<kind>/factory/`) are policy documents that `tools/factory_bindings.py` passes as absolute paths in the bindings' launch inputs. See [Profiles](profiles.md).

## Reuse of Archon's bundled workflows

| Bundled | Use in v2 | Reason |
| --- | --- | --- |
| Engine: DAG, loops, waits, child runs, state, artifacts, sandbox, subagents | Used directly | |
| `archon-implement` | Not used | It commits, installs dependencies and runs without a sandbox, and none of that can be switched off by input. v2's implementer adds the device sandbox, protected paths and the opus rule. |
| `archon-validate` | Not used | An agent discovers its checks. v2 runs the policy's checks deterministically, without device access. |
| `archon-review` | Not used | No scope value pins a local diff: an empty scope or a branch takes the branch's open PR, and its publish node posts there from inside the child, past the outbound leak filter. `rcf-deliver` keeps the pattern (route, lenses, verifiers) in its own read-only nodes ([Code review](#code-review)). |
| `archon-pr` | Not used | An agent node chooses the PR base and writes the title and body. That would bypass the outbound leak filter and the base the gate decides. |
| `archon-deliver` | Not used | It opens a draft PR before its review. v2 publishes only after its gates pass. |
| `archon-worktree-cleanup`, `isolation cleanup --merged` | Used after merges | |

## See also

- [Deliver a change](deliver.md)
- [Setup](setup.md)
- [Project policy](policy.md)
- [Issue intake](intake.md)
- [Analysis](analyze.md)
- [Bench](bench.md)
- [Glossary](glossary.md)
