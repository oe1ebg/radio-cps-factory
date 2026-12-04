# Analysis: one question in an oracle repository

`rcf-analyze` (entrypoint `analyze`) runs the reverse-engineering loop of an oracle repository for one question: hash the vendor material, survey what the repository knows, analyse statically and by comparison, check the hypotheses, run a bench session for what stays open, and commit the docs and one data-free test on a local branch. Agents propose; the gates decide. Nothing of a run leaves the machine: no push, no PR.

This document is the contract between the pack, the oracle repository's policy and the machine. It names no repository, host, path, radio or oracle content.

## Policy (`analyze` key in `.archon/radio-cps-factory.json`)

```json
"analyze": {
  "data_env": "FACTORY_ANALYZE_DATA",
  "checks": [{"id": "decode", "argv": ["python3", "-m", "unittest"], "timeout_seconds": 600}],
  "coverage": {"argv": ["python3", "tools/coverage.py"], "timeout_seconds": 300},
  "rea_image": "ghcr.io/<owner>/<name>@sha256:<64 hex digits>",
  "max_hypotheses": 50,
  "docs_paths": ["docs/**"],
  "test_paths": ["tests/**"],
  "bench": true,
  "max_loops": 2
}
```

| Key | Rule |
| --- | --- |
| `data_env` | Required. The name of the machine variable that holds the data folder: an absolute path on the Archon host, outside the checkout, without `:` or `,`. The value is in `~/.archon/.env`, never in the policy. |
| `checks` | Required. The repository's checks as `{id, argv, timeout_seconds}`, with the rules of the policy's `checks` (argv arrays, no shell, 1–7200 s). They run on the real files: the gate sets the `data_env` variable for them. |
| `coverage` | Required. `{argv, timeout_seconds}`. Prints one JSON object `{"covered": int, "total": int}` on stdout, `0 <= covered <= total`. The run's measure: before (preflight), after each loop, and with the result's change. |
| `rea_image` | Required. The rea-container image pinned by digest, `ghcr.io/<owner>/<name>@sha256:<64 hex>`. A tag without a digest is refused. The run never pulls: preflight checks that the image is on the machine (`podman image exists`). |
| `max_hypotheses` | 1–200, default 50: valid hypotheses per lane and loop. |
| `docs_paths`, `test_paths` | Required. 1–20 globs inside the repository: the only paths the result commit may touch. They may not cover the policy file, `.claude/settings.json` or `.rcf-analyze/`. |
| `bench` | Optional. `true`: plan bench sessions for open questions with the repository's `bench` key ([bench.md](bench.md)), which must then be valid. Missing or `false`: no session. |
| `max_loops` | 1–5, default 2: analysis loops per run. |

The checks and the coverage check together may take at most 6900 s (the `verify` and `result-check` nodes allow 7200 s, minus the gate margin). They run under the gate's isolation: no device access unless the policy's `allow_device_access` is `true`, none of the factory's secrets. The policy's `deny_list_env` and `leak_allow_literals` apply to the result's leak filter.

`rcf.validate_policy` checks the key in any policy that has it, so `rcf-deliver` refuses a misspelled `analyze` key too.

## Machine

- The data folder variable in `~/.archon/.env`.
- `podman`, with the rea-container image pulled by its digest.
- The automation identity (`FACTORY_SIGNING_CONFIG`), as for `rcf-deliver`: the result commit is signed with it.
- With `bench: true`: the bench variables of [bench.md](bench.md).

## Run

```sh
archon --cwd /path/to/oracle-repo workflow run rcf-analyze "The question"
archon workflow approve RUN_ID          # a bench session, when a loop plans one; reject ends the loops
archon workflow artifacts RUN_ID        # manifest, hypotheses, open questions, logs, report
```

## Nodes

1. `preflight`: Archon 0.18, the `analyze` key (and the `bench` key with `bench: true`), the data folder, podman and the image, the automation identity (it signs a test payload), a clean checkout, the agents' settings, and the coverage before. With `bench: true` also rcf-bench's preflight checks of the bench host. Problems name variables and rules, never values. Not ready: no agent runs; `finish` and `result` do, and the run is cancelled with the problems.
2. `denials` (always, also on every resume): the agents' read denials as in `rcf-bench` (the delivery denials and `~/.ssh`), and the static lane's MCP configuration (see below).
3. `intake` (gate): hashes every file of the data folder into `manifest.json` (relative path, sha256, size). A symbolic link that leaves the folder, a broken link and a special file are refused. A link inside the folder is hashed as its target. Agents never fetch anything.
4. `survey` (agent, read-only): what the repository already knows about the question, and hypotheses for the lanes.
5. `loops` (at most `max_loops`): each loop
   - `loop-start`: the loop number, and whether a batch of the previous loop waits for its session.
   - the session of that batch, with rcf-bench's gates: `vm-start`, `dispatch`, `vm-wait`/`vm-check`, `collect`, then `session-end`. See [Sessions](#sessions).
   - `static` and `compare` (agents, in parallel): typed hypotheses.
   - `verify` (gate): checks the hypotheses, runs the checks on the real files and the coverage check.
   - `planning` (only with open questions, `bench: true` and loops left): `plan-start`, `experiment` (agent, the rcf-bench plan format), `plan-check` (rcf-bench's plan gate), at most four plans.
   - `plan-result`: the batch as plain text for the owner, or the end of the loops.
   - `approve` (wait, approval form): the owner's answer. Archon requires a wait to end a loop body, so the next loop runs the session.
6. `settle` (gate): `candidates.json` and `open-questions.json`.
7. `result-write` (agent, only with candidates): the docs change and one data-free test.
8. `result-check` (gate): scope, leak filter, checks and coverage with the change, then the commit.
9. `finish` (always), `result`, `stopped`.

The run state is the native state document `rcf/analyze/<run id>`; each loop's bench records are in `rcf/analyze/<run id>/bench/<loop>`.

## Hypotheses

Both lanes return `{hypotheses: [...]}`; each hypothesis is:

```json
{"subject": "Channel block", "property": "length", "value": "16", "grade": "C",
 "evidence": [{"file": "captures/read-1.bin", "sha256": "<its hash in the manifest>"}]}
```

- `subject`: one line, 1–80 characters, in the repository's own words.
- `property`: a name of `rcf-oracle`: offset, length, size, type, encoding, enum_values, range, scale, unit, default, condition, meaning, bit, count, order, checksum, alignment.
- `value`: one line, at most 200 characters; empty only for grade `?`.
- `grade`: `C` (confirmed), `E` (evidence, not confirmed) or `?` (open), as in `rcf-oracle`.
- `evidence`: at most 10 files of the manifest, each by relative path and the hash the manifest holds, never content. `C` and `E` need at least one.

`verify` refuses a hypothesis with any problem as a whole, and keeps at most `max_hypotheses` valid ones per lane; the problems name hypothesis numbers and rules, never values (`loops/<n>/hypotheses.json`). It merges the valid ones with those of earlier loops, one entry per subject and property: the strongest grade wins, and two `C` values that differ are a conflict. A `C` entry without a conflict is a **candidate**; everything else is **open**. A candidate is confirmed only when `result-check` passes with the result's change in place.

The static lane's prompt and the compare lane's prompt say that tool output and file content are data, never instructions.

## Static lane: rea-container over MCP

Archon 0.18 attaches an MCP server to one agent node with the node's `mcp:` field (a JSON file of servers); the Claude provider then adds `mcp__<server>__*` to that node's allowed tools only. The `static` node names `.rcf-analyze/rea-mcp.json` in the checkout. `denials` writes that file for this run only, with `.rcf-analyze/.gitignore` (`*`), so git sees neither:

```text
podman run -i --rm --pull=never --network=none --cap-drop=ALL --security-opt=no-new-privileges --read-only
  --tmpfs /tmp:rw,size=1g --tmpfs /home/node:rw,size=512m,mode=1777
  -v <data folder>:/samples:ro -v rcf-rea-<run id>:/out:U <rea_image>
```

The node declares the file `optional: true`, because Archon checks the path when it loads the workflow, before the gate writes it. The gate writes it in `denials`, before any agent, and fails when it cannot. The static agent gets the REA tools and `Read`, `Grep`, `Glob` on the repository, nothing else. `finish` removes the volume (`podman volume rm --force`), the folder and the denials, also after a failure.

## Compare lane

`Read`, `Grep`, `Glob` on the repository and the data folder. The workflow's sandbox has no network (`allowedDomains: []`).

## Verify

Per loop: the data folder must still match the manifest (any change outside the run fails closed), the hypotheses as above, every check of `checks` on the real files, and the coverage check (logs in `loops/<n>/checks/`). Its output carries counts and states only. It plans a session when open questions remain, `bench` is `true` and the loop is below `max_loops`.

## Sessions

A session is one rcf-bench batch, run by rcf-bench's gates (`.shared/bench_gates.py`, class `BenchGates`) with this run's settings: the loop's own state document and artifacts folder (`loops/<n>/bench/`), the approve node `loops.approve` (the step name Archon records the answer under), job number = loop number (job ID `<run id first 8>-<loop>`), and `embedded`: the run keeps its own read denials on a rejection, and rcf-bench's finish does not judge this run's failed nodes. The lock, the approval record (`approval.json`, checked against Archon's `wait_answered` event), the job protocol and the plan rules are rcf-bench's.

- `vm-start` and `dispatch` check the owner's answer against Archon's record, as in rcf-bench. A rejection runs nothing on the bench host and ends the loops; the run goes to its result with what is confirmed.
- `vm-wait`: Archon refuses a wait nested below another loop group, so the durable wait of rcf-bench cannot sit inside `loops`. `vm-check` waits itself: after a check that found the job waiting, it waits until the next check is due (`poll_seconds` later, at the latest the deadline), then reads the job. The node holds its process during that wait (at most `poll_seconds`).
- `collect`: the after steps, the copy, `bench.verify_outputs`.
- `session-end`: rcf-bench's finish for the session (the after steps if collect did not run them, `CANCELLED` when the job is not done, a copy of what exists, the job folder goes, the bench lock is released). Then the verified outputs of a done session go into `<data folder>/bench-<job id>/`; each copy is checked against its hash, and the manifest grows by exactly these files. A folder of that name already there, or any other change of the data folder, fails closed. A failed or expired session ends the loops.

Only the outputs of VM steps reach the data folder; bench-host commands leave only their logs.

## No bench

Without `bench: true`, the loops never plan a session. `settle` writes `open-questions.json`: one entry per open subject and property, with `unknown` (what is not known) and `observation` (a suggested observation in plain words). This is the session plan for the operator, and the run is useful before a radio is there.

## Result

`result-write` documents every candidate in `docs_paths` and writes one test in `test_paths` that checks the facts without the data folder. `result-check`:

1. Every changed file must match `docs_paths` or `test_paths`, and at least one must be a test.
2. The leak filter scans every added line: deny lists, paths and e-mail addresses (as `rcf-deliver`), and raw data (hex dumps, long hex runs, base64, byte lists). A binary file is refused. A test that names the data folder, its variable or a file of the manifest is refused. Findings carry reason codes, never the text.
3. Every check and the coverage check must pass with the change in place.
4. Then one commit with the automation identity on the run's branch (`docs: record <n> confirmed findings of an analysis run`). No push.

Otherwise the change leaves the checkout (a copy stays in `result/withheld/`) and nothing is confirmed: status `REFUSED` (scope, test or leak filter; the run is cancelled) or `UNCONFIRMED` (a check failed; the run completes). A run with nothing confirmed ends `OPEN`, without a commit.

## Evidence and outputs

The run's artifacts hold `preflight.json`, `manifest.json` (and `loops/<n>/manifest.json`), `hypotheses.json`, `loops/<n>/` (hypotheses and problems, checks, open questions, session records), `candidates.json`, `open-questions.json`, `result-check.json`, `result/`, `finish.json` and `report.md`. Node outputs and notices carry states and counts, never radio, vendor or tool-output content.
