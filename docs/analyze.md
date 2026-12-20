# Analysis: one question in an oracle repository

`rcf-analyze` answers one reverse-engineering question in an oracle repository.
This page describes its nodes, its gates, its result and its publication.

**Contents**

- [Policy (`analyze` key in `.archon/radio-cps-factory.json`)](#policy-analyze-key-in-archonradio-cps-factoryjson)
- [Machine](#machine)
- [Data folder layout](#data-folder-layout)
- [Run](#run)
- [Nodes](#nodes)
- [Hypotheses](#hypotheses)
- [Grading](#grading)
- [Subjects](#subjects)
- [Scope](#scope)
- [Static lane: rea-container over MCP](#static-lane-rea-container-over-mcp)
- [Compare lane](#compare-lane)
- [Verify](#verify)
- [Interrupted loop](#interrupted-loop)
- [Sessions](#sessions)
- [No bench](#no-bench)
- [Result](#result)
- [Review](#review)
- [Generated files](#generated-files)
- [Item IDs](#item-ids)
- [Fresh base](#fresh-base)
- [Publication](#publication)
- [Evidence and outputs](#evidence-and-outputs)
- [Check the result commit's signature](#check-the-result-commits-signature)
- [UI-workflow questions](#ui-workflow-questions)
- [Decisions](#decisions)
- [See also](#see-also)

`rcf-analyze` (entrypoint `rcf-analyze`) runs the reverse-engineering loop of an oracle repository for one question: hash the vendor material, survey what the repository knows, analyse statically and by comparison, check and grade the hypotheses, run a bench session for the open questions that are bench work (kind `capture` or `bench_change`), and commit the docs, the notes and one data-free test on the run's branch.

- Agents propose; the gates decide.
- With `publication: "local"` (the default) a run pushes nothing and opens no PR.
- A bench session that the owner approved uses the bench: the bench host gets the lock, the job files and the approved bench commands, and its approved [input files](bench.md#inputs) go to the bench host and the VM. When the batch uses `{checkout}`, the repository at the session's commit goes to the bench host ([Checkout](bench.md#checkout)).
- With `"pull-request"` the `publish` gate pushes the signed result commit and opens a draft PR ([Publication](#publication)).
- A question of the kind `ui-workflow` records how the programming software behaves for the operator instead, in one private result file ([UI-workflow questions](#ui-workflow-questions)).

This document is the contract between the pack, the oracle repository's policy and the machine. It names no repository, host, path, radio or oracle content.

## Policy (`analyze` key in `.archon/radio-cps-factory.json`)

The `analyze` key, with every setting, its default and its limits, is in [Project policy reference](policy.md#analyze-key-analyze).

## Machine

- The data folder variable in `~/.archon/.env`.
- `podman`, with the rea-container image pulled by its digest.
- The automation identity (`FACTORY_SIGNING_CONFIG`), as for `rcf-deliver`: the result commit is signed with it.
- With `bench: true`: the bench variables of [bench.md](bench.md).
- With `ui_workflow`: the variable that `ui_workflow.evidence_env` names, for [UI-workflow questions](#ui-workflow-questions).
- With `publication: "pull-request"`: `gh` and push access to `target_remote`, as for `rcf-deliver` (`FACTORY_GH_TOKEN` when the machine sets it), and [Archon's forge config](setup.md#machine-setup) (setup step 7).

## Data folder layout

Every oracle repository uses this layout for its vendor material.

- `<project>_data/` sits next to the checkout, never inside it. The policy gate refuses a data folder inside the checkout.
- It holds vendor material only: CPS installers and program trees, firmware packages, manuals. Codeplugs, captures, radio reads and anything with personal data go to an encrypted probes folder or another private folder, never here.
- Layout:

  ```text
  <project>_data/
    cps/        one folder per version: cps-v<version>, and cps-v<version>-installer for the untouched download
    firmware/   one folder per model and version
    manuals/
  ```

- The folder is its own private git repository. Git tracks only these files:
  - `.gitignore`: `*` plus exceptions for the files below.
  - `README.md`: the layout and these rules.
  - `INDEX.md`: one row per item, with path, what, version, file count, source, date added, and the repository docs or tools that use it.
  - `MANIFEST.sha256`: made with `find cps firmware manuals -type f -print0 | sort -z | xargs -0 shasum -a 256`, checked with `shasum -a 256 -c MANIFEST.sha256`.
- Vendor binaries are never committed or pushed (licences, size). Back them up outside git.
- A file that holds an install key or a serial number stays out of the manifest: the hash of a short key can be guessed.
- The `data_env` variable points at `cps/`, not at the root. The CPS trees are then at the top of the run's data folder, so grading globs such as `cps-*/**` match. Firmware and manuals stay out of runs until the owner decides otherwise.
- A bench session adds its verified outputs as `cps/bench-<job id>/` ([Sessions](#sessions)). They can hold captures. Keep them out of git, `INDEX.md` and `MANIFEST.sha256`, and move them to the probes folder after review. A run that starts after the move does not see them.

## Run

In an oracle repository whose policy has an `analyze` key, with the data folder variable in `~/.archon/.env`, podman, and the rea-container image pulled by its digest ([Oracle repository setup](oracle-repo-setup.md), [Machine](#machine)):

```sh
archon workflow run --workflow oe1ebg/radio-cps-factory:rcf-analyze --project <project> --message "The question"   # installed
archon workflow run --workflow rcf-analyze --project <project> --message "The question"                         # linked
archon workflow answer --ref REF --choose approve          # token mode: a bench session, when a loop plans one; reject ends the loops
archon workflow answer --ref REF --choose approve          # token mode: or review findings still kept (review-owner); reject withholds the result
# REF is the wait's ref, as `archon workflow attention RUN_ID` lists it
archon workflow artifacts RUN_ID        # manifest, hypotheses, open questions, logs, report
```

In App mode, approve, reject and resume through `archon serve`: its Console or its API ([Continue a run](setup.md#continue-a-run)).

- The run has two kinds of wait. The attention text says which one: a bench session, or the [review](#review) of the result.
- The run commits the docs and one data-free test on its branch only when every check passes with them.
- With the default `publication: "local"` it never pushes; with `"pull-request"` a gate pushes the signed commit and opens a draft PR, one analysis at a time per repository (or, with `lock: "topic"`, per topic).
- What stays open is in the run's artifacts as `open-questions.json`.
- Each entry has a kind: `capture` and `bench_change` entries are work for the next session at the radio, `static` and `review` entries are desk work.

## Nodes

The diagram shows one analysis run of a protocol question. A failed preflight and a busy lock go straight to `finish` and `result`. A [UI-workflow question](#ui-workflow-questions) runs the `ui` agent in place of `static` and `compare`, and goes through the `review` group without a write or an agent review: `review-end`, the owner's wait, then `result-check`.

```mermaid
flowchart TD
  preflight["preflight gate: policy, data folder, podman, identity; repository lock in pull-request mode"] --> denials["denials, request"]
  denials --> intake["intake gate: manifest of the data folder"]
  intake --> survey["survey agent: knowledge and scope"]
  survey --> lockgate["lock gate: with lock topic, the scope's lock and open result PRs"]
  lockgate --> loopstart
  lockgate -->|"busy"| finish
  subgraph loops["loops: at most max_loops"]
    loopstart["loop-start"] --> session["bench session, if one was approved: vm-start, dispatch, vm-wait, collect, session-end"]
    session --> static["static agent: rea-container, no network"]
    session --> compare["compare agent"]
    static --> verify["verify gate: grading, checks, coverage"]
    compare --> verify
    verify --> planning["planning: experiment (agent), plan-check (gate)"]
    verify -->|"nothing to plan"| planresult
    planning --> planresult["plan-result: batch in plain text"]
    planresult --> approve["approve: the owner"]
  end
  approve -->|"next loop"| loopstart
  planresult -->|"no more loops"| settle["settle gate: candidates, open questions, fresh base"]
  settle -->|"candidates"| write
  subgraph review["review: until result-check decides"]
    write["result-write agent"] --> lenses["route agent, lens agents"]
    lenses --> verifiers["three verifiers per blocking finding"]
    verifiers --> reviewgate["review-gate: pass, rewrite or ask"]
    reviewgate -->|"pass"| check["result-check gate: review, paths, markers, leak filter, checks, commit"]
    reviewgate -->|"still kept"| owner["review-owner: approve or reject"]
  end
  reviewgate -->|"rewrite, once"| write
  owner -->|"next iteration"| check
  check -->|"first refusal, fixable codes only: rework, once"| write
  check --> finish["finish"]
  settle -->|"nothing confirmed"| finish
  finish --> publish["publish gate: pull-request mode pushes and opens a draft PR, local mode keeps it"]
  publish --> result["result"]
```

1. `preflight`: Archon 0.19, the `analyze` key (and the `bench` key with `bench: true`), the data folder, podman and the image, the automation identity (it signs a test payload), a clean checkout, the agents' settings, and the coverage before.
   - With `bench: true` also rcf-bench's preflight checks of the bench host and, when `FACTORY_BENCH_JOB_KEY` is set, of the [job signing key](bench.md#job-signing-key).
   - With `publication: "pull-request"` and `lock: "repository"` also no open result PR and the repository's lock ([Publication](#publication)); with `lock: "topic"` the `lock` node does both after the survey.
   - Problems name variables and rules, never values.
   - A running `archon serve` and, in token mode, the wake watcher (`archon workflow wake --watch`) read `~/.archon/.env` only when they start: after you set the data variable there, restart them.
   - Without the restart, every step the server executes fails with "The machine variable … is not set": `preflight` when the server started the run, or the first step after an approval when the CLI started it.
   - Not ready: no agent runs; `finish` and `result` do, and the run is cancelled with the problems.
2. `denials` (always, also on every resume): the agents' read denials as in `rcf-bench` (the delivery denials and `~/.ssh`), and the static lane's MCP configuration (see below).
3. `intake` (gate, after `request`): hashes every file of the data folder into `manifest.json` (relative path, sha256, size), and for a [UI-workflow question](#ui-workflow-questions) every file of the UI evidence folder into `ui-manifest.json`. A symbolic link that leaves the folder, a broken link and a special file are refused. A link inside the folder is hashed as its target. Agents never fetch anything.
4. `survey` (agent, read-only): what the repository already knows about the question, the canonical subjects ([Subjects](#subjects)), hypotheses for the lanes, and the scope: the data files the question applies to ([Scope](#scope)).
5. `lock` (gate): with `lock: "topic"`, takes the lock of the survey's scope and checks the open result PRs ([One analysis per topic](#one-analysis-per-topic)). Busy: no loop runs; `finish` and `result` do, and the run is cancelled as `LOCKED`. Otherwise it passes and does nothing.
6. `loops` (at most `max_loops`): each loop
   - `loop-start`: the loop number, whether a batch of the previous loop waits for its session, the policy's grading rules as text for the lanes, the file of canonical subjects, and (first loop) the survey's scope checked against the manifest.
   - the session of that batch, with rcf-bench's gates: `vm-start`, `dispatch`, `vm-wait`/`vm-check`, `collect`, then `session-end`. See [Sessions](#sessions).
   - `static` and `compare` (agents, in parallel): typed hypotheses and search notes. For a UI-workflow question, `ui` (agent) in their place: observations.
   - `verify` (gate): checks the hypotheses and the search notes, applies the grading rules, runs the checks on the real files and the coverage check.
   - `planning` (only with an open question that is bench work, `bench: true` and loops left): `plan-start`, `experiment` (agent, the rcf-bench plan format), `plan-check` (rcf-bench's plan gate), at most four plans; a plan with no steps stops the planning at once.
   - `plan-result`: the batch as plain text for the owner, or the end of the loops. A plan with a VM step also ends the loops when the [job signing key](bench.md#job-signing-key) is not set or cannot sign; the run's end reason names the key. A loop whose `static` or `compare` node failed stays open and does not count toward `max_loops` ([Interrupted loop](#interrupted-loop)).
   - `approve` (wait, approval form): the owner's answer. Archon requires a wait to end a loop body, so the next loop runs the session.
7. `settle` (gate): `candidates.json` and `open-questions.json` (at most `max_open_questions`). With candidates, it gives the result a fresh base ([Fresh base](#fresh-base)). For a UI-workflow question it then writes the result file itself.
8. `review` (only with a result to write; at most `RESULT_ITERATIONS`, six, in `.shared/analyze_gates.py`): the loop that carries the result until `result-check` decides. Archon requires a wait to end a loop body, so each iteration first decides about the previous one. Each iteration:
   - `review-start` (gate) reads the run state: a write round, nothing to write (a finished review waits for the owner's answer or for `result-check`), or done.
   - In a write round, `result-write` (agent): the docs change with grade markers, the notes, and one data-free test; it can run the checks ([Result](#result)). Then the review of that change by agents that did not write it, and the `review-gate` ([Review](#review)).
   - `review-end` (gate): after a finished review, `review-ask` (issue comment) and `review-owner` (wait, approval form) when blocking findings are still kept, or for every UI-workflow result. The owner's answer goes to `result-check` in the next iteration.
   - `result-check` (gate), when the review passed or the owner answered: the review, paths, generated files, new item IDs, grade markers, notes, the test's source, leak filter, checks and coverage with the change, then the commit. A first refusal with [fixable codes](#rework-round) only opens one rework round.
   For a UI-workflow question the loop runs without a write: `review-end` asks the owner, and the next iteration runs `result-check`.
9. `finish` (always), `publish` (always; it releases the analysis lock after the PR exists), `ready` (only with `publication_ready`) ([Publication](#publication)), `result`, `stopped`.

The run state is the native state document `rcf/analyze/<run id>`; each loop's bench records are in `rcf/analyze/<run id>/bench/<loop>`.

## Hypotheses

Both lanes return `{hypotheses: [...], notes: [...]}`; each hypothesis is:

```json
{"subject": "Channel block", "property": "length", "value": "16", "grade": "C",
 "evidence": [{"file": "captures/read-1.bin", "sha256": "<its hash in the manifest>"}],
 "location": "ChannelReader.Read, offset 0x10",
 "observation": {"kind": "capture", "text": "Record one read and compare the block."}}
```

- `subject`: one line, 1–80 characters, in the repository's own words.
- `property`: a name of `rcf-oracle`: offset, length, size, type, encoding, enum_values, range, scale, unit, default, condition, meaning, bit, count, order, checksum, alignment.
- `value`: one line, at most 200 characters; empty only for grade `?`.
- `grade`: `C` (confirmed), `E` (evidence, not confirmed) or `?` (open), as in `rcf-oracle`.
- `evidence`: at most 10 files of the manifest, each by relative path and the hash the manifest holds, never content. `C` and `E` need at least one.
- `location`: one line, at most 200 characters: where in the evidence the finding is (tool, symbol or offset; for example a class and method, an address or an offset). Required for `C` and `E` from the static lane; optional for the compare lane; empty counts as missing.
- `observation`: optional, `{kind, text}`: what could settle an `E` or `?`. `kind` is `static` (another static reading), `capture` (record what the program and the radio exchange), `bench_change` (change one setting and compare before and after) or `review` (a person decides). `text` is one line, at most 300 characters; an empty one counts as none. Any other shape refuses the hypothesis. When the leak filter finds a deny-list term, a path, an e-mail address or raw data in the text, the text is withheld; the kind and the hypothesis stay, and the open question says that the text was withheld.

`verify` refuses a hypothesis with any problem as a whole, and keeps at most `max_hypotheses` valid ones per lane; the problems name hypothesis numbers and rules, never values (`loops/<n>/hypotheses.json`). Then it applies the grading rules ([Grading](#grading)).

A search that found nothing is not a value: the lane reports it as grade `?` with an empty value. A `?` never conflicts with the other lane's `C` or `E` and is never a candidate. An absence that the material shows (a reply without a checksum) is a finding with a value, and can conflict like any other.

**Search notes**

- `notes` holds at most 50 `{subject, text}` (one line each, at most 80 and 200 characters): what a lane looked at and ruled out.
- A note is not a finding. It is never merged, so it is never a candidate and never conflicts.
- `verify` stores the notes of each loop, and `report.md` lists them for the reviewer.
- A note that breaks the format or that the leak filter finds something in is left out. `loops/<n>/hypotheses.json` records what was left out (`dropped`: lane, number, rules or reason codes, never text).

**Merge**

- It merges the valid ones with those of earlier loops, one entry per subject (any case, any white space) and property: the strongest grade wins, and two values of the same grade in `commit_grades` that differ in more than white space are a conflict.
- Case counts in a value.
- A conflict stays on its entry for the rest of the run, with the lanes and loops that disagreed (`conflict_with`).
- The entry keeps the winner's observation, also a withheld one, or the other one's when the winner has none.

An entry whose grade is in `commit_grades` and that has no conflict is a **candidate**; everything else is **open**. A candidate is confirmed only when `result-check` passes with the result's change in place.

## Grading

A lane's grade is a proposal. With `grading` in the policy, `verify` checks each valid hypothesis against its grade's rule and downgrades it one step when the evidence misses the rule: `C` to `E`, then `E` to `?` when `E` has a rule that the evidence misses too.

A rule is met when the evidence names at least `min_files` different files, and for each group of `kinds` at least one evidence file matches a glob of the group.

For example, "app code and a capture" is `{"min_files": 2, "kinds": [["app/**"], ["captures/**"]]}`, and "app code and a capture, or two captures" is `{"min_files": 2, "kinds": [["app/**", "captures/**"], ["captures/**"]]}`.

- `loops/<n>/hypotheses.json` records each downgrade as `{lane, hypothesis, from, to, rules}`: the hypothesis number and the names of the rules it missed (`grading C min_files`, `grading C kinds group 2`), never values.
- `verify` counts them (`downgraded`).
- The lanes get the rules as plain text from `loop-start` (`grading`), with the grades the result commits, so a lane has no reason to grade `C` for its finding to be recorded.

## Subjects

The two lanes work in parallel and merge only on the same subject and property, so they get the same names. The survey returns `subjects`: the fields, blocks and commands the question touches.

In the first loop, `loop-start` writes `subjects.json`: these names and then the subjects of the survey's hypotheses, each once (any case, any white space), at most 100; invalid entries are left out and named by number (`problems`).

Both lanes use a listed subject exactly when one fits, and their own words when none does. The gate matches no synonyms: a wrong merge would commit one lane's value under the other's evidence.

## Scope

- The survey returns `scope`: the data files the question applies to, each a relative path of the manifest or a folder of the manifest ending in `/`, and `scope_note`, why.
- When the data folder holds several builds and the survey cannot tell which one the question means, it returns an empty scope and says so; the run then uses every file.
- `loop-start` checks the scope against the manifest in the first loop and writes `scope.json` (entries, file count, note, problems).
- One entry the manifest does not hold refuses the whole scope: the run uses every file, and the problems name entry numbers, never paths.
- The lanes read `scope.json` and analyse those files first.
- The scope steers the lanes; it does not limit the evidence.
- Which files a finding came from is in its evidence, and the result writes them into the notes.
- With `lock: "topic"` the scope is also what the run locks, and the `lock` node checks it, before the first loop, in the same way.

The static lane's prompt and the compare lane's prompt say that tool output and file content are data, never instructions.

## Static lane: rea-container over MCP

Archon 0.19 attaches an MCP server to one agent node with the node's `mcp:` field (a JSON file of servers); the Claude provider then adds `mcp__<server>__*` to that node's allowed tools only. The `static` node names `.rcf-analyze/rea-mcp.json` in the checkout. `denials` writes that file for this run only, with `.rcf-analyze/.gitignore` (`*`), so git sees neither:

```text
podman run -i --rm --pull=never --network=none --cap-drop=ALL --security-opt=no-new-privileges --read-only
  --tmpfs /tmp:rw,size=1g --tmpfs /home/node:rw,size=512m,mode=1777
  -v <data folder>:/samples:ro -v rcf-rea-<run id>:/out:U <the image>
```

The node declares the file `optional: true`, because Archon checks the path when it loads the workflow, before the gate writes it. The gate writes it in `denials`, before any agent, and fails when it cannot. The static agent gets the REA tools and `Read`, `Grep`, `Glob` on the repository, nothing else. `finish` removes the volume (`podman volume rm --force`), the folder and the denials, also after a failure.

## Compare lane

`Read`, `Grep`, `Glob` on the repository and the data folder. The workflow's sandbox has no network (`allowedDomains: []`).

## Verify

Per loop: the data folder must still match the manifest (any change outside the run fails closed), the hypotheses and the grading as above, every check of `checks` on the real files, and the coverage check (logs in `loops/<n>/checks/`).

Its output carries counts and states only. It plans a session when `bench` is `true`, an open question is bench work (kind `capture` or `bench_change`) and the loop is below `max_loops`.

With the bench, these questions are selected before all others, so a `static` or `review` question never takes their place within `max_open_questions`. When no open question is bench work, the loops end and the end reason says so.

## Interrupted loop

When the `static` or `compare` node of a loop fails (for example on a usage limit), `verify` does not run and Archon fails the `loops` group at the end of that iteration; the run goes on through `finish` and `result` and fails.

`plan-result` reads Archon's node outcomes (`$NODE_OUTCOMES_FILE`): a failed lane leaves the loop open (a failed lane entry is always the current iteration's, because the group fails at the end of it and a resume runs it again), and the loop does not count toward `max_loops`.

The resume, Archon's own after a provider limit resets or the owner's ([Continue a run](setup.md#continue-a-run)), runs the same iteration again, and the gates repeat the loop under its number:

- `loop-start` returns the loop's stored start. When its session ended already, without the session: the bench host is not touched again, and `session-end` returns its stored record, so the outputs the session took into the data folder are used as they are.
- Both lanes run again, also when only one of them failed: half a loop is not verified.
- A second failure of the same loop ends the loops. The next resume closes the loop without running the lanes, and the run goes to its result with what earlier loops confirmed. When no loop was verified (loop 1 failed twice), the result is `INCOMPLETE`, not `OPEN`: nothing was analysed.

A loop that analysed and found nothing, a rejected or failed session, and a failure of any other node still count. Outcomes that are missing or of another shape count the loop too.

## Sessions

A session is one rcf-bench batch, run by rcf-bench's gates (`.shared/bench_gates.py`, class `BenchGates`) with this run's settings:

- the loop's own state document and artifacts folder (`loops/<n>/bench/`);
- the approve node `loops.approve` (the step name Archon records the answer under);
- job number = loop number (job ID `<run id first 8>-<loop>`);
- `embedded`: the run keeps its own read denials on a rejection, and rcf-bench's finish does not judge this run's failed nodes.

The lock, the approval record (`approval.json`, checked against Archon's `wait_answered` event), the job protocol and the plan rules are rcf-bench's.

- `vm-start` and `dispatch` check the owner's answer against Archon's record, as in rcf-bench. A rejection runs nothing on the bench host and ends the loops; the run goes to its result with what is confirmed.
- `vm-wait`: Archon refuses a wait nested below another loop group, so the durable wait of rcf-bench cannot sit inside `loops`. `vm-check` waits itself: after a check that found the job waiting, it waits until the next check is due (`poll_seconds` later, at the latest the deadline), then reads the job. The node holds its process during that wait (at most `poll_seconds`).
- `collect`: the after steps, the copy and, for a VM job, `bench.verify_outputs`.
- `session-end`: rcf-bench's finish for the session (the after steps if collect did not run them, `CANCELLED` when the job is not done, a copy of what exists, the job folder goes, the bench lock is released).
  - Then the verified outputs of a done session go into `<data folder>/bench-<job id>/`; each copy is checked against its hash, and the manifest grows by exactly these files.
  - A folder of that name already there, or any other change of the data folder, fails closed.
  - A failed or expired session ends the loops.

Only the outputs of VM steps reach the data folder. Files that bench-host commands write to `{job}/out` are copied to the session's artifacts, not to the data folder.

**Data files can leave the Archon host.** A VM step of a session may name files of the data folder, or files of the repository, as [inputs](bench.md#inputs). They go, unfiltered, to the bench host and the VM: at most 5 files and 20 MiB together, each approved by the owner with its hash, never copied back.

`finish` removes the job folder on the bench host; the VM agent removes its own copies, which no gate can check. A data input must be in the run's manifest and still match it.

Naming a data file as an input adds its path to the run's local records and the approval text, and its name to the job's `JOB.json` and `SHEET.md`; it adds nothing to notices, issue comments, the PR body or commits.

## No bench

Without `bench: true`, the loops never plan a session. `settle` writes `open-questions.json`: at most `max_open_questions` entries, each with `subject`, `property`, `unknown` (what is not known), `observation` (a suggested observation in plain words) and its `kind`.

The observation is the one a lane proposed. A conflict is always of kind `review`, and the gate's sentence names the lanes and loops that disagree. When no lane proposed an observation, the kind is `review` and the sentence says that a person decides how to settle the point. When the leak filter withheld a proposed text, the kind stays and the sentence says that the text was withheld.

The `capture` and `bench_change` entries are the operator's session at the radio; `static` and `review` entries are desk work. The run is useful before a radio is there.

- The open entries (one per subject and property) are ranked, so the same entries always give the same list: the survey's canonical subjects first (the survey reads the question), then conflicts, then grade `E` before `?`, then entries more lanes touched, then the order first seen.
- The rest stay in `hypotheses.json` only.
- `verify` writes its selection per loop (`loops/<n>/open-questions.json`) for the experiment plan; with the bench it ranks the bench work first ([Verify](#verify)).

## Result

`result-write` documents every candidate in `docs_paths` with its grade marker, records each in the notes file, and writes one test in `test_paths` that exercises code on synthetic bytes, without the data folder. It states each fact once in the docs, preferably in one table per section or subject with the subject in every row and the marker in the last column.

For each selected open question (`open-questions.json`) that the docs do not mark yet, it adds one `[?]` line at its subject, which names the subject and the property and states no value. Conflicting values stay out of the docs. Open entries that were not selected stay in `hypotheses.json` only.

The agent has no shell. Its node tool `run_check` (`mcp__archon__run_check`) runs one check of `analyze.checks` by id on the checkout as it is, as `verify` and `result-check` run it: under the gate's isolation, with the data folder variable set, and what the check leaves in the checkout is undone while the agent's own changes stay.

It runs only while the result is written, and refuses a change with a file outside `docs_paths` and `test_paths` or with a leak finding (rule 7). It also returns `test_rules`: the codes of `result-check`'s static test rules that the change breaks as it is now, `test` (a test reads the docs, or the change has no test) and `data_name` (a test names the data folder or a data file; such a change is also refused). They come from the same function `result-check` judges with, as codes only. `result-check` applies further rules, so a passing `run_check` with an empty `test_rules` does not show that the change passes the gate.

It runs no coverage check. Logs go to `result/agent-checks/`. The result only informs the agent; `result-check` runs every check again and decides.

**Grade marker.** A committed fact carries its grade in its paragraph, list item or table row: `[C]` or `[E]`, with the brackets, upper case. For example `The channel block is 16 bytes long [C].` or a table row `| Channel block | length | 16 | [C] |`. A line that says something is not known yet carries `[?]`, for example `The checksum algorithm is not known yet [?].`

**Notes file.** The run's notes file is `notes_path`, or its own new file in `notes_dir`. `settle` names it for the result agent, and `result-check` uses that recorded path. It holds one line per committed fact with its marker, its subject, its location exactly as the lane gave it, and every evidence file by its relative path in the data folder, for example:

```text
- [C] Channel block / length: 16. Location: ChannelReader.Read, offset 0x10. Evidence: app/v5/main.bin, captures/read-1.bin.
```

The evidence files say which build the finding came from.

`result-check`:

1. Every changed file must match `docs_paths` or `test_paths`, and at least one must be a test.
2. Grade markers: the gate reads each changed file in `docs_paths` as Markdown blocks: a paragraph (lines up to a blank line), a list item with its wrapped lines, a table row, a quote line or a fence line.
   - A heading is not a block.
   - A block records a finding when it names a candidate's subject and states that candidate's value (both whole words, any case, any white space).
   - Every such block that holds an added line must carry the candidate's marker anywhere in the block, or `[?]` on the line that names the subject when it says the point is not known yet.
   - A block that records a finding without its marker is refused.
   - A block that names the subject without the value states no finding (a heading, a status line, a lead-in), and needs no marker.
   - A subject named only in a reference does not count either: the text of a Markdown link with a target (`[text](target)`), or a quoted name after `section` or `§` (`section "Channel record: name field"`).
   - A `[?]` line is accepted for any subject: the gate cannot tell whether it also states a value, so the prompt forbids that and the owner's review checks it.
3. Notes: the notes file must exist and hold, for every candidate, one line with its marker, its subject, its location (when it has one) and each of its evidence files. With `notes_dir`, the notes file must be new (added, not modified) and the only change in that folder, at any depth: a changed, deleted or second file there is refused. Problems name candidate numbers and the notes file, never values or other files.
4. The test's source: a test whose added lines name a docs folder (the fixed folders of `docs_paths`, as a string or followed by `/`), the notes path, the notes folder (as a string or followed by `/`), or a string that ends in `.md` is refused. A test checks code, not the wording of the docs.
5. Generated files: no changed file may match `generated_paths` ([Generated files](#generated-files)).
6. Item IDs, with `new_id`: every new item ID is one of this run ([Item IDs](#item-ids)).
7. The leak filter scans every added line: deny lists, paths and e-mail addresses (as `rcf-deliver`), and raw data (hex dumps, long hex runs, base64, byte lists).
   - The base64 check skips the exact paths of the manifest's files, because the notes must name them and a deep path with mixed-case names looks like base64; base64 anywhere else on the line is still refused.
   - A binary file is refused.
   - A test that names the data folder, its variable or a file of the manifest is refused.
   - A file counts by its path in the data folder, anywhere in the text, or by its basename when that has 6 or more characters and an extension, as a whole token or path segment.
   - A word such as `config` is no file name, and the basenames of files in a version-control folder (`.git`, `.hg`, `.svn`) never count alone.
   - Findings carry reason codes, never the text.
8. Every check and the coverage check must pass with the change in place.
9. Then one commit with the automation identity on the run's branch (`docs: record <n> graded findings of an analysis run`). No push here; `publish` decides.

What the gate cannot check:

- The marker rule finds a fact by its subject and value. A fact written without the subject's words (a pronoun, a synonym) or with the value in other words (`sixteen` for `16`) is not found, and a heading is not checked. One marker covers its whole block, so a paragraph with two facts of the same grade needs it once.
- A search that found nothing, written as a value of grade `C` or `E`, is not recognised, and neither is a search note written as a hypothesis. The prompts forbid both; the owner's review checks it.
- Whether the docs state a value of an open question in other words. The prompt forbids it.
- The test check reads the lines the change adds to a test file only. It does not see a path built at run time from pieces, a docs file read through code outside the test, or a test that reads the docs through a helper module. A docs glob that starts with a wildcard (`**/*.md`) gives no fixed folder; then only the notes path or notes folder and the `.md` rule apply.
- Whether the test fails when the documented layout changes. The gate cannot change the layout and rerun the test. The prompt asks for a test built from the same layout facts the docs state (offsets, lengths, bits, scale), that puts known values at those positions in synthetic bytes and decodes them; the owner checks this in review.

Otherwise the change leaves the checkout (a copy stays in `result/withheld/`) and nothing is confirmed: status `REFUSED` (a rule before the checks; the run is cancelled) or `UNCONFIRMED` (a check failed; the run completes). A first refusal with fixable codes only is not final: it opens the [rework round](#rework-round).

A run with nothing confirmed ends `OPEN`, without a commit (`INCOMPLETE` when no loop was verified, see [Interrupted loop](#interrupted-loop)).

Before these rules, `result-check` checks the [review](#review): it commits only a change that the review read, with the review passed or approved by the owner. Otherwise the result is `REFUSED` with `review`.

A `REFUSED` result records its reason codes in `result-check.json` (`codes`): `review` (no finished review, the owner did not approve, or the change is not the reviewed one), `empty` (nothing changed), `scope` (rule 1, a file outside the paths), `test` (rule 1, no test, or rule 4), `facts` (rules 2 and 3, the markers and the candidate lines), `notes` (rule 3, the `notes_dir` rule), `generated` (rule 5), `new_id` (rule 6), and the leak filter's codes (rule 7).

The ended comment on the issue posts them ([intake.md](intake.md)).

### Rework round

A first refusal whose every code is fixable by the result agent does not end the run. The fixable codes are `test`, `data_name`, `scope`, `new_id` and `facts` (`FIXABLE_CODES` in `.shared/analyze_gates.py`). `result-check` then answers `REWORK`, posts the notice "Analysis result sent back once", and records the rework in the run state (`result_rework`). It keeps a copy of the refused files in `result/rework/withheld/`. It takes only these files out of the checkout: files outside `docs_paths` and `test_paths`, generated files, and files without a copy (a deletion or a link). The other refused files stay in the checkout.

- The next iteration of the `review` group opens one more write round. `review-start` does not change the checkout: `result-write` continues from its files there. It gets `result/rework/brief.json`: the reason codes, the problem lines, the leak findings as file and reason codes, and which files are still in the checkout (`in_checkout`) and which are not (`left_out`). Never matched text or file content.
- A resumed rework round continues from the files as they are in the checkout, like any interrupted round.
- The review reads the reworked change as for any write. Its round number follows the last one, so kept findings go to the owner, not to a rewrite. A passed or approved review binds to the reworked change; an edit after it is refused with `review`, as always.
- `result-check` then decides again, and that decision is final. A second refusal ends the run, also with fixable codes only.
- A refusal with any other code ends the run at once: `review`, `empty`, `notes`, `generated`, `binary`, any leak code, or a mix of fixable and other codes. A UI-workflow result gets no rework: the gate writes that file. `UNCONFIRMED` is no refusal and gets no rework.
- The run state allows one rework round per run. A resume does not grant a second one, and `result-check` returns the recorded `REWORK` until the rework round's review has finished.
- The rework round is a new run of `result-write`, with its own `maxBudgetUsd`, as for a rewrite round.
- `report.md` names the rework round and its codes. `result/rework/refusal.json` holds the first refusal.

## Review

`result-check` cannot tell whether the text says what the evidence supports. The `review` group does that before it, one round per write; the [rework round](#rework-round) is one more write. The four lenses share one prompt (`review-lens`), and each node names its lens. None of its agents wrote the result. Each runs in a fresh session with `Read`, `Grep` and `Glob` only, under the workflow's sandbox: no network, no device, no write access, and it posts nothing.

```text
review-start -> result-write -> review-diff -> review-route -> review-lenses -> lenses
             -> review-findings -> review-verify-1..3 -> review-gate
```

**Hypothesis IDs.** `H<n>` is the position of an entry in the merged `hypotheses.json`, counted from 1. A merge never reorders or drops an entry, so the ID holds across loops. `review-start` writes the IDs once, to `review/hypotheses.json`, with `expected` per entry: `fact` (a candidate), `open` (a selected open question) or `none`.

**Lenses.** The gate (`review-lenses`) selects them:

| Lens | Checks | Kinds | Runs |
|---|---|---|---|
| `evidence` | each claim matches the grade and evidence of a hypothesis | `overclaim`, `unsupported` | always |
| `completeness` | every `fact` and `open` entry appears | `missing` | always |
| `consistency` | no contradiction with the docs; new IDs and cross-links | `contradiction` | when the route agent (small model) asks for it |
| `code` | the code part of the diff, with the evidence bar of a code review: proved defects only | `code` | when the result changes code |

A result changes code when a changed file matches `test_paths`, or does not match `docs_paths`. So the data-free test counts.

**What the review never asks for.** There is no refuted hypothesis: what a lane ruled out is a [search note](#hypotheses), which is not a finding and stays out of the docs. The review asks for no value of an open point, none of the values of a conflict, and nothing for an entry with `expected: none`. The lens and verifier prompts say so.

**Findings.** Each names a file and a line, a kind, `blocking` or `note`, one line of text (at most 300 characters) and a hypothesis ID where one applies. `review-findings` refuses a finding, and records its codes without its text, when:

| Code | Reason |
|---|---|
| `anchor` | the line is not a line of the new file inside a hunk of the diff |
| `hypothesis` | the hypothesis ID does not exist |
| `needs_hypothesis` | an `overclaim` or `missing` finding names no ID |
| `kind` | the kind is not one of the lens |
| `text` | empty, more than one line, or too long |
| `shape` | any other malformed finding |

**Votes.** Three verifiers judge each valid blocking finding. A finding that two or more reject becomes a note. A missing vote upholds it.

**Decision** (`review-gate`):

- No kept blocking finding: the review passes.
- Kept findings after round 1: `result-write` runs once more, with `review/1/brief.json` as its brief.
- Kept findings after round 2, or after the rework round: the owner decides.

**Round 2** checks each finding that round 1 kept. Its lens runs again and resolves it when it is fixed. A finding that its lens does not resolve stays kept, without a second vote, with the file and line of round 1. A new finding, also a note, closes no earlier one.

**The owner's stop.** `review-owner` waits; nothing is committed or published meanwhile. The findings are in `review/report.md`. The wait ends the iteration; `result-check` reads the answer in the next one.

- **Approve:** `result-check` runs on the change as written, with all its rules. A draft PR holds the review's counts only.
- **Reject:** `result-check` withholds the change (a copy stays in `result/withheld/`): `REFUSED` with `review`.
- Without an answer of the owner, `result-check` fails and the change stays in the checkout; on a resume `review-end` asks again.
- The owner's text is written to `report.md`. Nothing executes it, and it goes into no PR.

**Failure.** A failed review agent fails the `review` group, and the run fails through `finish` and `result`. The round stays open. A resume repeats it: `result-write` continues from its own change.

## Generated files

A generated file is made from other files by a tool: an index, a list of open items, a count. Two runs that both edit one conflict, so a result never writes it.

Do not commit generated files. The repository's tool builds them when someone needs them, and git ignores them.

- `analyze.checks` and the coverage check compare no committed copy: there is no stale check. A check or a coverage command that needs a generated file builds it from the sources.
- The repository's own CI keeps generated files current: it builds them from the sources, so a broken generator fails CI, and there is no committed copy that can be out of date.
- `generated_paths` guards the rule. A result that adds, changes or deletes a matching file is refused (`generated`). This covers a repository that still tracks such a file, and a new file at a generated path that git does not ignore. Stop tracking a generated file before you rely on the rule: a check that rewrites a tracked file leaves the checkout dirty, and the gate fails.

## Item IDs

Two runs that both take the next free number give two items the same ID. With `new_id`, a new ID is built from the **issue or question key** and a letter suffix instead:

- The issue or question key names the question of a run: the issue number (`12`), or for a run without an issue `q` and the first 8 hex digits of the SHA-256 of the request text (`q3f9a01b2`). Surrounding white space in the request is ignored.
- The suffix is 1 or 2 lower-case letters. With `U-{issue}{suffix}` the run of issue 12 may add `U-12a`, `U-12b`, …, `U-12aa`.

`result-write` gets the template with the key filled in. An existing item keeps its ID.

**What `result-check` looks at.** It reads the start of the name and of every ATX heading (`# …`) of each changed file in `docs_paths` that is no test and no generated file. In a heading it skips a leading `` ` ``, `*`, `[` or `(`.

The text looks like an item ID when it starts with the template's letters (same case), an optional `-`, `_` or `.`, a number or `q` and 8 hex digits, and optionally lower-case letters (directly, or 1 or 2 after the template's separator before `{suffix}`), with no further letter or digit after it.

So with the letters `U`, `U7`, `U-7` and `U-12a` look like IDs; `USB2` and `U-turn` do not.

An ID is new when no name and no heading of a file in `docs_paths` at `HEAD` starts with it. Every new ID must be the template with this run's key and a suffix; otherwise the result is refused (`new_id`). The reason names a count, never the ID.

Limits:

- Table rows, list items, folder names and underlined (setext) headings are not read.
- The gate does not parse the file. Every line that reads as an ATX heading (up to 3 spaces, 1 to 6 `#`, then a space or tab) counts, in any file of `docs_paths` that it reads: also a line in a fenced code block, or a comment in a YAML or shell file. This holds for new IDs and for IDs that already exist at `HEAD`.
- Other words that start like an ID are refused too: with the letters `P`, a new heading `P25 mode`. Choose letters that your headings and file names do not otherwise use.
- Two runs with the same key can choose the same ID when neither sees the other's result. With `publication: "pull-request"` one analysis runs at a time per repository, and an open result PR stops the next one; with `lock: "topic"` a live run or an open result PR of the same question key stops the next one, whatever its scope. With `"local"`, merge the result of a run before you start another on the same issue or question.

## Fresh base

- The run's branch is cut from the target when the run starts, and a run can take hours.
- Before the result agent writes (only when `settle` has candidates), the gate fetches `target_branch` from `target_remote` and fast-forwards the run's branch to it with `git merge --ff-only`.
- This is allowed only when the branch has no commit of its own and no tracked change.
- It is a fast-forward of an unpublished branch, never a rebase or a rewrite.
- When the branch moved, the coverage check runs again, and that count is the coverage before in the report and the PR.
- A failed fetch, a branch with its own commits, a tracked change or a failed fast-forward keeps the old base: the run state records `fresh_base` with `fresh: false` and the reason (`fresh-base.json`).
- Both modes do this; only `publish` depends on it.

## Publication

With `publication: "pull-request"`:

- **The result branch.** Before the PR list and the lock, preflight puts a checkout whose branch does not start with `archon/task-rcf-analyze-` (a [run started through the API](setup.md#start-a-run-through-the-api)) on `archon/task-rcf-analyze-<first 8 characters of the run ID>`, created at HEAD. If it cannot, the run stops before an agent starts.
- **One analysis at a time per repository** (`lock: "repository"`). Preflight lists the open PRs with `gh`.
  - A PR whose head branch starts with `archon/task-rcf-analyze-` stops the run: "An analysis result PR is open (#<n>); merge or close it before the next run".
  - When `gh` cannot list them, the run stops too.
  - Then preflight takes the repository's lock, the native state document `rcf/analyze-lock`, with the run's ID by compare-and-set.
  - A live run that holds it stops the run ("Another analysis run of this repository is active"); a holder that has ended is taken over.
  - `publish` releases the lock only while this run holds it, after success and failure, and after the PR exists, so the next run's preflight sees the open result PR.
  - A run that no longer holds the lock when it publishes (a resumed run: an earlier `publish` pass released it, and preflight does not run again) takes it back by compare-and-set when it is free or its holder has ended.
  - Then it checks for an open result PR as preflight does: one that another run opened while the lock was free, or a `gh` that cannot list them, refuses.
  - A live other holder, or a lock that cannot be taken, refuses too.
  - A doubt keeps the lock; a run that ends before `publish` leaves it to the next run, which takes it over.
  - A resumed run holds no lock until its `publish`, so another analysis can start meanwhile; the resumed run's `publish` then refuses while that run is live or its result PR is open.
  - Resume a run before starting the next analysis of the repository.
  - A live run that holds a [topic](#one-analysis-per-topic) also stops this one.
- **`publish`** runs after `finish`.
  - It pushes only a `COMMITTED` result, and only when the commit is HEAD, the checkout has no tracked change, the base was fresh, the target has not moved past the commit the fast-forward recorded (it fetches again), every commit after the target carries the automation signature, and the branch is a result branch (`archon/task-rcf-analyze-…`), neither the target branch nor a detached HEAD.
  - A moved target ends as `NOT_PUBLISHED` ("the target moved; the result stays local"): start a new run.
- **Title and body.** The title is the commit subject. The [outbound allowlist](#outbound-allowlist) builds both.
  - The body's fields are the status, the confirmed count, the coverage before and after, the open question count and the number of test files.
  - With a review: its counts (rounds, kept, notes, refused). The question, the test file names and the review's lines stay out; reviewers read them in the issue, the PR's diff, `report.md` and `review/report.md`.
  - The last line is `Fixes #<n>` only for a run from an issue whose result is committed with no open question; `Refs #<n>` for any other run from an issue; no line without an issue.
  - A value the allowlist does not admit withholds the PR (`NOT_PUBLISHED`, "The outbound allowlist withheld the PR", reason codes only).
  - Then the outbound leak filter of `rcf-deliver`'s publish scans the title, the body and the commit messages; a finding withholds the PR (`NOT_PUBLISHED`, reason codes only).
- **Push and PR.** `git push <remote> HEAD:refs/heads/<branch>`, never with force, then a draft PR to `target_branch` with the typed forge call `pr.create`. Before the push, the run's repository must be the one the remote pushes to and, when `FACTORY_GH_TOKEN` is set, the forge's account must be the token's ([Forge credentials](architecture.md#forge-credentials)). Without `publication_ready` the PR stays a draft. Nothing merges; the owner reviews and merges it.
- **`ready`** runs after `publish` only with `publication_ready: true` and a PR that `publish` opened (`ready_due`).
  - It applies `rcf-deliver`'s ready rule to the result PR ([Ready rule](architecture.md#ready-rule)): the same wait as the `ci` gate, up to the policy's `ci_wait_seconds`, with the checks required as `ci_checks` says, for the result commit.
  - Green: it marks the PR ready with the typed forge call `pr.ready`. Anything else (a conflict, a failed or unfinished check, a moved head, the `factory:conflict` label) leaves it a draft.
  - `publication.json` gets `ready: {status, reasons, draft, failed, unfinished}`, the run state `publication.ready`, `report.md` one line. One notice says "marked ready" or "stays a draft" with the reason codes only.
  - The run's result does not change: the node passes whatever the rule says. It never merges.
  - The body's last fixed line says that the run marks the PR ready when the ready rule allows it.
- **Result.** `publication.json` in the artifacts, `{status, branch, pr_url}` in the run state. With a topic, `publication.json` also has `topic_lock` (the release) and, when the run pushed or tried to, `scope_record`. `NOT_PUBLISHED` makes the run's result not ok, with the reason; the commit stays on the local branch. The report names the PR.

### One analysis per topic

With `lock: "topic"`, a run excludes only the analyses that can collide with it. Its **topic** is the survey's scope ([Scope](#scope)) and its question key ([Item IDs](#item-ids)). Two topics collide when their question keys are equal, or when their scopes overlap: an entry is equal, or a file or folder of one is inside a folder of the other.

- **When.** The scope is known only after `survey`, so preflight neither lists PRs nor takes a lock; the `lock` node does both. A run never waits: when its topic is busy, it ends as `LOCKED` (not ok, with the reason; no reason codes). It has then run the `survey` agent and, for an issue, posted the started comment.
- **Lock.** One native state document, `rcf/analyze-topic-lock`, holds every topic holder: `{holders: {<run id>: {entries, question, taken_at}}}`, `{}` when free.
  - A run adds all its scope entries in one compare-and-set, so it never holds a part of its scope and two runs cannot deadlock.
  - A live holder with a colliding topic stops the run; ended holders are removed.
  - A document of another shape stops every run until the owner repairs it.
  - A state document holds at most 60,000 characters. When several very large scopes fill it, the next run stops as `LOCKED`, and the reason names the limit.
- **Every file.** A run whose scope is empty or refused uses every file: it takes the repository's lock and is stopped by any open result PR, as with `lock: "repository"`. So does a scope too long to record (more than 16,000 characters as JSON).
- **Repository's lock.** The repository's lock and the topic holders exclude each other, whatever `lock` each run started with: every take writes its own document, then reads the other one. Of two runs that race, one or both stop.
- **Open result PRs.** `publish` records the topic of its result PR in `rcf/analyze-pr-scope/<branch suffix>` (the part of the branch name after `archon/task-rcf-analyze-`) before it pushes.
  - An open result PR with a colliding record stops the run; one with another topic does not.
  - The record is the only source: the PR's text is never read.
  - An open result PR without a readable record stops every topic run: one opened with `lock: "repository"`, by a run that used every file, or whose record could not be written. In the last case the `publish` reason says so.
- **Release and resume.** `publish` releases the topic after success and failure, after the PR exists; a run that ends before `publish` stays a holder until a later run removes it. Before it pushes, `publish` takes the same scope again and checks the open result PRs again, also when the run still holds it. So a resumed run is checked, and a run is refused when `gh` cannot list the PRs or a PR without a readable record appeared meanwhile.
- **What it does not prevent.** A file that every result edits, such as one coverage table or status line, still conflicts when two result PRs are merged. And a result is published only while the target has not moved past its base: when another result PR is merged between a run's `settle` and its `publish`, the run ends `NOT_PUBLISHED`.
- **Switching on.** A run keeps the pack and policy it started with. Resume or abandon unfinished runs of an older pack before you set `"topic"`: they do not see topic holders.

With `publication: "local"`, `publish` returns `KEPT_LOCAL` and pushes nothing; without a committed result it returns `SKIPPED`.

## Evidence and outputs

- The run's artifacts hold `preflight.json`, `request.json`, `manifest.json` (and `loops/<n>/manifest.json`), `scope.json`, `subjects.json` (the canonical subjects), `hypotheses.json`, `loops/<n>/` (hypotheses, problems, downgrades, search notes and what was left out, checks, open questions, session records), `candidates.json`, `open-questions.json`, `review/` (hypothesis IDs, per round the diff, findings and brief, and `report.md`), `result-check.json`, `result/` (with `result/rework/` after a [rework round](#rework-round)), `fresh-base.json`, `finish.json`, `publication.json` (with `pr-body.md` when a PR was due) and `report.md` (with the notes of every review round, the refused count, the owner's text, the search notes and how many were left out). With `publication: "local"` the review's notes stay in these files.
- Node outputs and notices carry states and counts, never radio, vendor or tool-output content.

## Outbound allowlist

One shared primitive in `.shared/leakguard.py` (`compose`, `build`) builds outbound text only from fixed templates and allowlisted values. A deny list stops only wording someone already knows about; the allowlist is closed by construction.

- **Templates.** Each output has fixed text in the code, with one place per slot. A template whose places are not its slots cannot be made.
- **What a slot admits.**
  - A count: an integer from 0 to 999999.
  - A code from an explicit set: grades (`C`, `E`, `?`), gap kinds, status words, lane names.
  - An ID that its pattern matches whole, at most 16 characters: an observation ID such as `UI-0001`.
  - A list of up to 50 codes or IDs.
  - A slot may render an absent value as a fixed mark (`-`).
- **Refusal.** Any other value, a missing or extra field, or something that is not a template withholds the whole text before any of it is built: `allow_value`, `allow_slot`, `allow_template`. The text is withheld, never redacted, and the refusal carries reason codes only, never the value.
- **Second check.** The deny-list scan (the outbound codes of the leak filter, with the policy's deny lists, `leak_allow` and `leak_allow_literals`) then checks the built text. A finding withholds it too.
- **Who uses it.**
  - Every notice of `rcf-analyze` and its `stage` and `status` labels. A notice the allowlist withholds is not sent; a notice never fails a gate.
  - The result commit's subject, and the result PR's title and body ([Publication](#publication)).
  - The UI-workflow result's outbound table: per observation of the run its ID, grade, gap kind and conflicting IDs ([Who sees the result](#who-sees-the-result)).
- **Not yet.** The oracle, bench, deliver, triage and refresh workflows, the bench notices of a session inside an analysis run, the issue comments and the owner's attention text keep their own outbound paths. Their move to the primitive is a later issue.

## Check the result commit's signature

The result commit is signed with the automation identity's SSH key. `git log --format='%G? %h %s'` shows `U` (or `N`) in a checkout whose allowed signers file does not hold that key. To verify it locally, add the automation identity's public key to an allowed signers file and point git at it:

```sh
echo "<automation e-mail> namespaces=\"git\" <contents of the automation public key>" >> ~/.config/git/allowed_signers
git config gpg.ssh.allowedSignersFile ~/.config/git/allowed_signers
git log --show-signature -1
```

The e-mail and the public key are those of the automation identity (`FACTORY_SIGNING_CONFIG`: its `email` and `public_key`). `%G?` then shows `G` for the result commit.

## UI-workflow questions

A question of the kind `ui-workflow` asks how existing programming software behaves for the operator: its ordered steps, branches, prerequisites, validation, confirmations, what a transfer overwrites, and how the operator recovers from a failure. Product design for the shared Rigpack UI and for the application built on it reads these observations. The run records them in one private file of the oracle repository. It writes no docs with grade markers and needs no test.

### Kind and policy

- The request sets the kind with one line, `Question kind: ui-workflow`, in the run's message or the issue body (the label's case does not matter, the value may stand in backticks). Without the line the question is a protocol question, as before. A repeated line or another value refuses the request (`kind_line_invalid`, [Question kind line](intake.md#question-kind-line)).
- The policy admits the kind with `analyze.ui_workflow: {evidence_env, result_path}` ([Analyze key](policy.md#analyze-key-analyze)). Without the key, a UI-workflow request is refused (`ui_workflow_not_admitted`).
- `evidence_env` names the variable of a second data folder: manuals, screenshots and captures of the software's UI. It follows the data folder's rules: an absolute folder outside the checkout, not a link, and neither it nor the data folder holds the other. The policy admits it; no run asks for it. `intake` hashes it into `ui-manifest.json`, and the run refuses a change of either folder.
- `result_path` is the one JSON file that a UI-workflow result commits, outside `docs_paths`, `test_paths` and `generated_paths`.
- A UI-workflow run always takes the repository's lock (with `lock: "topic"` too): every such run writes the same file and the same ID sequence.

### Observations

The `ui` lane proposes one observation per step. The file holds, per observation:

| Field | Meaning |
|---|---|
| `id` | `UI-0001`, `UI-0002`, …: one sequence per oracle repository. The gate assigns it once and never renumbers it, across loops, resumes and later runs. |
| `workflow`, `order` | The task the step belongs to and its position in it. A later survey (navigation, grid and form editing, bulk operations, import and export, defaults) is another `workflow` value. |
| `description`, `branches` | What happens, and each branch as `{condition, next}`, where `next` names another observation's ID. |
| `prerequisite`, `validation`, `confirmation`, `transfer_scope`, `recovery` | The step's conditions, checks and confirmations, what a transfer transfers or overwrites, and how the operator recovers. |
| `scope` | `{cps_version, models, firmware}`. A model-specific difference is a second observation with its own `models`. |
| `grade`, `evidence_type`, `evidence`, `inference`, `gap`, `gap_kind` | The grade, `documented` or `bench-observed`, the evidence files (`{root, file, sha256}`, root `data` or `ui`, as the manifests list them), the inference, and what stays open with its kind (`static`, `capture`, `bench_change`, `review`). |
| `conflicts_with` | The IDs of observations this one contradicts. |

Every field above is neutral. The file keeps the vendor's own words apart: `vendor` maps an ID to `{wording, locations}`, the screen titles, field labels and messages and where each is in the evidence (page, screenshot region, timestamp). Images stay in the evidence folder; the file names them by root, path and hash.

### The gate

`verify` takes an observation into the run's inventory only when it passes; `result-check` checks the whole file again against HEAD. Both fail closed, and their problems name rule codes and numbers, never text.

- `C` needs at least one evidence file, an `evidence_type` and a scope that names a model or a CPS version. `E` needs an `evidence_type` and a stated `inference`. `?` needs a stated `gap`. A gap needs its `gap_kind` (`ui_grade`).
- Each evidence file is in the manifest of an admitted root, with its hash (`ui_evidence`). Nothing else is admitted.
- A branch and a conflict name another known ID (`ui_branch`, `ui_conflict`). A proposal that names a proposal the gate refused is refused too.
- IDs are well formed and unique; every ID at HEAD stays; the new IDs follow HEAD's highest without a gap; an ID this run assigned is not taken at HEAD (`ui_id`). Two UI-workflow results that were not merged one after the other fail here: merge one before the next run, as for [Item IDs](#item-ids).
- An observation graded `C` never changes; the lane can update one graded `E` or `?` (`ui_update`). A different observation is a new entry with `conflicts_with`: both stay for review, and no value is dropped.
- The leak filter scans the neutral fields with the deny lists and for paths, e-mail addresses and raw data (`ui_neutral`), and the vendor fields and the scope for raw data (`ui_raw`). The file references evidence; it never holds it.

### Bench

A gap of kind `capture` or `bench_change` goes to the existing bench session ([Sessions](#sessions)): the open question's subject is the observation's ID. The owner's ask for the batch and its full detail, `batch.txt`, say `This batch is meant to close: UI-0003, UI-0007.`: the IDs, never the gap's text. A long ask may shorten the sentence; `batch.txt` always keeps it. The next loop's lane can then update those observations from the session's outputs.

### Review and commit

- `settle` gives the result a fresh base, then the gate writes the file from the run's inventory. No agent writes it.
- The agent review does not run: the `review` group runs without a write. `review-end` always asks the owner: the [ask](architecture.md#ask-format) has counts and the file's path in the checkout, and ends with `Full detail: run artifact ui/report.md` (the run's IDs, grades and conflict pairs). The owner reads the file in the checkout.
- Approve runs `result-check` in the next iteration: the owner's answer and the change the owner read (an edit is refused), the file as the only change, the gate above, and the policy's checks (no coverage). Then one commit with the automation identity, `docs: record UI-workflow observations of an analysis run`. Reject withholds the file.

### Who sees the result

- The file is committed on the run's branch of the oracle repository, a private repository, and stays there: as a local commit, or in a draft PR with `publication: "pull-request"`.
- What leaves the oracle repository about the observations goes through the [outbound allowlist](#outbound-allowlist) only. Node outputs and notices hold counts, the issue comments their fixed templates. The PR title and body hold the status, the counts of new, updated, open and conflicting observations, and a table of the run's observations: ID, grade, gap kind and the IDs it conflicts with. No observation text, no vendor wording, no evidence path.
- The handoff to Rigpack and to the application built on it is a maintainer's task outside the workflow. A maintainer turns observations into requirements; a requirement that depends on an observation graded `?` stays out.

## Decisions

The owner decided on 2026-12-07 not to add three points of the design.

- **No export of synthetic fixtures for now.** The product repositories get no test fixtures from an oracle repository through this workflow. When a product repository needs such fixtures, that is a new, separate issue.
- **No `archon-investigate` or `archon-plan` for the survey and the experiment plan.** The `survey` and `experiment` nodes are bound to this workflow's gates (manifest, grading, scope, the rcf-bench plan format and approval) and to the leak filter. Archon's generic workflows do not know them.
- **The owner reviews a UI-workflow result, not the agent review (2026-12-13).** The review lenses are built around hypothesis IDs and a written docs change; a file that the gate writes gives them nothing to review. The owner already reads every UI-workflow result before it is committed.
- **No policy key that narrows the agents' tools.** `rcf-analyze.yaml` fixes each agent node's tools as part of its contract (read-only lanes, MCP only in the static lane). A policy key would make this behaviour depend on the target repository and would weaken the contract tests (`tests/test_rcf_contracts.py`).

## See also

- [Analyze key](policy.md#analyze-key-analyze)
- [Oracle repository setup](oracle-repo-setup.md)
- [Bench](bench.md)
- [Issue intake](intake.md)
- [How it works](architecture.md#analysis-in-an-oracle-repository)
- [Glossary](glossary.md)
