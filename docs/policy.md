# Project policy reference

Every key of a target repository's policy, for all workflows. The policy is the project's descriptor `.archon/factory.json` merged over its profile ([Descriptor and profiles](#descriptor-and-profiles)), or, until the project has moved, its file `.archon/radio-cps-factory.json`.
The gates refuse a key that they do not know.

**Contents**

- [Descriptor and profiles](#descriptor-and-profiles)
- [Project policy: `.archon/radio-cps-factory.json`](#project-policy-archonradio-cps-factoryjson): the top-level keys
- [Bench key (`bench`)](#bench-key-bench)
- [Analyze key (`analyze`)](#analyze-key-analyze)
- [Triage](#triage)

## Descriptor and profiles

A project holds `.archon/factory.json` and its `AGENTS.md`, nothing else of the factory:

```json
{"schema_version": 1, "profile": "product", "checks": [...], "protected_paths": [...]}
```

- `profile` is one of `oracle` and `product` (rcf workflows), or `site`, `service` and `pack` (the Archon Software Factory). See [Profiles](profiles.md).
- For an rcf profile, every other key is a key of the table below (not `schema_version`). A key in the descriptor replaces the profile's value of that key whole: the merge is by top-level key, not deep. A key that the profile has and the descriptor lacks keeps the profile's value.
- The descriptor holds names of variables, never values, and nothing outside its project. A string (a key included) that is a URL (`https://…`, `git@host:…`), a path outside the project (`/…`, `~`, `..` segments, a drive letter), or a repository reference (`owner/name@ref`, `host.example/owner/name`, a name ending in `.git`) is refused, naming the key path and the rule, never the value. Paths and globs relative to the project (`tools/ci.sh`, `.archon/**`) pass. `seed_sources` entries must be a project's name alone, without `/`. A relative path whose first segment holds a dot and is followed by a slash (`app.v2/**`) reads as a host name and is refused: use the old file until a rule fits it.
- The rea-container image has a host and an owner in its name, so a descriptor names the variable that holds it: `analyze.rea_image_env` (see [Analyze key](#analyze-key-analyze)).
- Preflight runs the leak filter over the descriptor and the profile first. A finding stops the run with `descriptor_leak` and the reason codes; a deny-list variable that cannot be read stops it with `descriptor_unscannable`.
- The descriptor file is always protected: the merged `protected_paths` gain `.archon/factory.json` when no glob of them covers it.
- An unknown profile (or an rcf profile on the Software Factory side, and the reverse), an unknown key, or another `schema_version` stops the run (`profile_unknown`, `descriptor_invalid`).
- **One source.** A checkout with both `.archon/factory.json` and `.archon/radio-cps-factory.json` stops with `policy_two_sources`. With only the old file, the policy is that file, as before; that path goes when every project has moved.
- A run reads the descriptor from the target branch and the profile from the pack copy it froze. It records the digest of each and of the merged policy; evidence binds to the merged digest.
- A descriptor for the Software Factory (`site`, `service`, `pack`) takes only these keys besides `schema_version` and `profile`: `validate_command`, `in_work_label`, `member_issues`, `land_gate`, `shadows`, `drain`, `drain_size`, `merge_queue`. They override the profile's settings, except `merge_queue` (`true` or `false`), which only says whether the binding script binds the [merge queue step](profiles.md#merge-queue-step).

## Project policy: `.archon/radio-cps-factory.json`

Preflight refuses a key that is not in this table, and a value of the wrong type (`"false"` is not `false`).

Path globs work as in gitignore: `*`, `?` and `[...]` stay within one path segment; `**` as a whole segment matches any number of segments (`dir/**` is the whole tree, `**/x` is `x` at any depth). The specification check reports a glob in `affected_paths` only when some path can match both it and a protected or safety glob, and its stop message names each pair.

| Key | Meaning |
| --- | --- |
| `schema_version` | `1` |
| `checks` | `[{id, argv, timeout_seconds}]`, run at every round. Required. `timeout_seconds` is 1–7200, default 300. The timeouts of `checks` and of all oracle checks together may be at most 6900 seconds: one gate node runs them, and Archon ends that node after 7200 seconds. |
| `oracle_checks` | Checks that compare the product with the oracle. A check may name `{oracle}` in its argv: for each check, the gate copies the oracle's pinned checkout (every file it tracks at the pinned commit, as committed, without `.git`; a local folder with no tracked files, outside git or ignored in an enclosing repository, as it is, without `.git`; a local folder in a repository whose commit git cannot read fails the check) to a temporary folder under `~/.archon/radio-cps-factory/oracles/copies/`, replaces `{oracle}` with that folder, and removes it after the check, also after a failure, a timeout or a signal from Archon (cancel, abandon, node timeout). A copy that cannot be removed fails the check. The check may write there; the oracle source and the clone stay unchanged. A check of an oracle with `runner_env` (in `oracles`) may hold the whole argument `{oracle_runner}`: the gate replaces it with the command in that variable, whose value may itself use `{oracle}`. Records keep the placeholders; the output masks the paths, the command and each of its parts of 3 characters or more (a shorter part, such as the option `-m`, stays). Requirements with `verification: oracle` need them. |
| `oracle_fixtures` | Globs of the exported fixtures. They must also be in `protected_paths`. Their digests must not change during a run. |
| `protected_paths` | Globs only the owner may change. Agents' edits there are reverted. Nothing is protected by default except the descriptor `.archon/factory.json`: list the old policy file here to protect it (a running order uses the policy frozen at its start, so a change takes effect for runs started after the owner merges it). `dir/*` is refused here and in `safety_paths`: write `dir/**` for the whole tree, or name the files. |
| `safety_paths` | Radio-safety code: write paths, session machine, refusal tests. Only opus edits them, and only that part of an order runs on opus, and the owner approves such a specification (`approve_safety_changes`, default `true`). |
| `safety_requirements` | Spec IDs every safety change must cite, for example the backup-before-write rule. |
| `approve_safety_changes` | Default `true`: the owner approves every specification that touches `safety_paths`. |
| `qa_allowed_executables` | The only `argv[0]` values QA tests may use. No shells. |
| `generate` | Commands the gate runs before the commit, for files the agents cannot produce in their sandbox: `[{id, argv, timeout_seconds, outputs, when_changed}]`. `outputs` lists the files or globs a command may write (required); `when_changed` lists the inputs that make it run (empty: every round that changed files). For example, `pnpm install --lockfile-only` with outputs `["pnpm-lock.yaml"]` and when_changed `["**/package.json", "pnpm-workspace.yaml"]`. Their timeouts count with the checks. The outputs must be inside the order's `affected_paths` like any other change. |
| `qa_setup` | Commands that prepare QA (builds). They may not change tracked files. A command that fails makes QA fail at that commit. Their timeouts together may be at most 3300 seconds. |
| `deny_list_env` | Environment variables that hold a deny list: either the path of a file with one pattern per line, or the patterns themselves separated by `\|` or newlines. Patterns are case-insensitive regular expressions. A pattern needs at least 3 characters; a shorter one stops the run with an error that does not show it. A value that contains `/` or starts with `~` or `.` is a path and must name a readable file; preflight stops when it does not. Put a pattern with `/` or a leading `.` in a file. Required when an oracle has a `source_env` (an oracle desk): the policy then needs at least one deny list variable, here or in an oracle's own `deny_list_env`. An oracle with only fixtures and checks needs none. |
| `leak_allow` | Callsign-shaped tokens (at most 50, each at most 16 characters) that the callsign detectors let pass in the owner's text and in outbound text (PR title and body, commit messages, specification text). Every other detector and every deny term still applies, and oracle answers ignore the list. |
| `leak_allow_literals` | Exact strings (at most 20, each 8 to 200 printable characters with a `/` and no spaces) that every scan except the oracle answers' masks, also when they hold a deny term: a dependency's repository URL in a manifest or lock file, say. Matched case-sensitively; the rest of the line is scanned as before. |
| `commit_trailers` | Trailer keys (at most 10) for commits whose project hook requires a trailer, such as `Kit-Port`. Each entry is a key, or `{key, pattern}` with a regular expression that the whole value must match. The specification may set `trailers` as `{key, value}`: spec-check refuses an unknown key, a value that is not one printable line of at most 200 characters or does not match its pattern, and a value that fails the outbound leak filter. The owner sees them in the review, every round's commit carries them, and the PR body lists them. The implementer may return `commit_trailers` for keys the specification does not set, checked the same way at the checkpoint; the next brief's `trailers_refused` names any refused one with its reason, never its value. Without the key, no trailer is added. |
| `ci_checks` | Default `true`. `false` says the project has no CI: the ready rule then skips its check point (conflict, base, branch and head still count). |
| `ci_wait_seconds` | Default `1800`, whole number `0`..`6900`. How long the `ci` gate (and `rcf-analyze`'s `ready` node, with `analyze.publication_ready`) waits for the checks of the published commit, and `rcf-refresh` for the checks of the PRs it put back to draft and pushed; `0` reads once and never waits. |
| `refresh_prs` | Default `false`. When `true`, the project opts into the `rcf-refresh` workflow: it merges the target into the project's open factory PRs that are behind it and pushes only a clean merge whose checks pass (see [Refresh of open PRs](architecture.md#refresh-of-open-prs)). It does nothing until a refresh binding is registered. Preflight merges into no PR. |
| `oracles` | Several oracles, for shared code such as a kit used by more than one radio family: `[{id, source_env, runner_env, fixtures, checks, deny_list_env}]`. Replaces `oracle`, `oracle_checks` and `oracle_fixtures`; see [Several oracles](architecture.md#several-oracles). `runner_env` names the variable that holds the oracle's own command, for a project whose tracked files must not name the oracle's tools: an argv as a JSON array of strings, or one command line, split without a shell. The policy names only the variable; the value lives in `~/.archon/.env`. Only that oracle's checks may use `{oracle_runner}`, and a check that uses it without `runner_env` is a policy error. Preflight and the check report an unset or malformed variable, and one whose command uses `{oracle}` for an oracle without `source_env`, by its name, never its value. |
| `oracle` | `{enabled, source_env}`. `source_env` names the variable that holds the oracle source: a local directory, or a repository reference (`owner/repo[@ref]` on GitHub, or a git URL ending in `.git`, optionally `@ref`). The policy names only the variable; the value lives in `~/.archon/.env`. |
| `spec_file`, `requirement_pattern` | Default `SPEC.md` and `R\d+[a-z]?`. `spec_file` is a path inside the repository. `requirement_pattern` is a regular expression without capture groups: each whole match is one ID, so write a group as `(?:...)`. |
| `spec_files` | Globs (1 to 20, matched as for `protected_paths`) of the files that hold the requirement IDs, for a specification kept as several files, such as OpenSpec's `openspec/specs/*/spec.md`. When set, it replaces `spec_file`, also the product profile's. The known IDs are the matches of `requirement_pattern` in every tracked file the globs match. Preflight stops a run when the globs match no tracked file, or match one that is not a file inside the repository, such as a link to a file outside it. The ID rule for OpenSpec: the ID sits in the requirement title, for example `### Requirement: R5.1 Back up before a write`, with `requirement_pattern` set to `R\d+(?:\.\d+)?`. Then `spec_refs` and the specification gate work as with one file. A project with `openspec/` also names the run's change directory in the specification, `openspec/changes/<issue>-<slug>/`, and continues the issue's active change. Each round's checkpoint then checks that no active change is left and that every declared change of behaviour (`spec_change`, `["new"]`) changes its spec file; see [OpenSpec change directory](architecture.md#openspec-change-directory). The ID does not come from the capability and requirement name, because a title change would then break every reference to it. |
| `rulings_file` | A path in the repository with the owner's standing rulings: decisions already made for this project. It must be in `protected_paths`, so only the owner changes it. The specification agent reads it and does not list a decision that a ruling settles; it names the ruling in the summary instead. The gate is unchanged: decisions, new dependencies, safety paths and large orders still need the owner. Archon's own rulings (`archon workflow rule`) belong to one item, so they cannot hold a project's standing answers. |
| `always_affected` | Globs (at most 20) of files that change with almost every order, such as a version file or a generated manifest. The specification gate adds them to every specification's `affected_paths`, so changing them needs no path review. They do not count toward `approve_over_affected_paths`. The spec review shows them on their own line, and the PR body lists them. The policy check refuses a glob that overlaps `protected_paths` or `safety_paths`. |
| `max_rounds` | 1–8, default 4. |
| `max_qa_retries` | 0–4, default 2. QA-only retries (QA left requirements untested, the candidate is unchanged). They do not use up `max_rounds`. |
| `max_review_rounds` | 0–4, default 2. Rounds that blocking findings of the code review start. They do not use up `max_rounds`. At the limit the owner decides. |
| `approve_over_requirements`, `approve_over_affected_paths` | Default 15 and 40 (0–20 and 0–200). Raised from 8 and 15 after 16 of 25 specifications went to the owner for size alone (#82). A specification with more requirements, or with more entries in `affected_paths`, needs the owner's approval; the review states the size. |
| `publication` | `pull-request` (default), `push` or `none`. |
| `seed_sources` | Registered Archon projects this project may seed from (run inputs `seed` and `seed_paths`): a full key (`owner/name`), or the name alone when exactly one registered project has it, so that the tracked policy need not name the owner. Empty or missing: no seed. |
| `stack` | Default `true`: stack on the last PR of the open `rcf-deliver` PR stack. Several independent stacks stop the run at init; set `target_ref`. A run from an issue never stacks. |
| `target_remote`, `target_branch` | Default `origin`, `main`. |
| `allow_device_access` | Default `false`: no command gets device access. Leave it `false` and use `radio` instead. |
| `radio` | One radio: `{port_env, setup, checks: [{id, argv with {port} and optionally {out}, timeout_seconds, writes, operator}], lock_wait_seconds}`. See [Physical radio](architecture.md#physical-radio). Needs oracle checks. The timeouts of all radio checks (default 600 each) and every `lock_wait_seconds` (default 1800) together may be at most 21300 seconds. |
| `radios` | Several radios on several ports: a list of the same objects, each with an `id`. Replaces `radio`. A radio on the bench host adds `host_env` and `checkouts_env` (both or neither): the variables that hold the bench host's SSH alias and its checkouts folder. Its `port_env` then holds the port path on the bench host. See [Bench](bench.md). |
| `bench` | The bench host and its VM agent, for `rcf-bench`: `{host_env, jobs_env, checkouts_env, vm_env, libvirt_uri_env, agents, agent_start_seconds, vm_tools, commands: [{id, argv, params, timeout_seconds}], max_steps, wait_seconds, poll_seconds, lock_wait_seconds, queue_wait_seconds}`. `agents` lists the VM agents, each `{id, task}` (one command agent, for example); `agent_task` is refused (use `agents`). The run then starts the VM and the task of the agent the batch needs. `vm_tools` is a repo-relative WinGet configuration file; `vm-start` checks that the VM has its fingerprint and installs nothing (the helper `tools/bench_vm_tools.py` applies it). `commands` are the only bench-host commands a batch may use; `params` maps each `{name}` in `argv` to the pattern its value must match. See [Bench key](#bench-key-bench) and [Bench](bench.md). |
| `analyze` | One analysis question in an oracle repository, for `rcf-analyze`: `{data_env, checks, coverage, rea_image or rea_image_env, max_hypotheses, docs_paths, test_paths, notes_path or notes_dir, generated_paths, new_id, grading, commit_grades, max_open_questions, bench, max_loops, publication, publication_ready, lock, ui_workflow}`. `publication` is `local` (default) or `pull-request`. `lock` is `repository` (default) or `topic`. `rea_image` is pinned by digest. See [Analyze key](#analyze-key-analyze) and [Analysis](analyze.md). |
| `check_niceness` | Whole number 0–19, default 10. Every command the gate runs from the policy (`checks`, `oracle_checks`, `generate`, `qa_setup`, local radio checks, the implementer's `run_check`; rcf-refresh's and rcf-analyze's checks too. Radio checks on a bench host are unchanged) starts through `nice -n <value>`, inside the isolation prefix, so a parallel build cannot starve the machine. 0 turns it off. There is no I/O throttling: macOS `taskpolicy -b` or Linux `ionice -c3` would make timeouts much more likely; a project that wants one puts it in the check's own `argv`. |
| `check_jobs` | Whole number 1–1024, unset by default. Caps the parallel jobs of those commands: the gate sets `RCF_CHECK_JOBS`, `CARGO_BUILD_JOBS`, `RUST_TEST_THREADS`, `MAKEFLAGS=-j<n>` and `PYTEST_XDIST_AUTO_NUM_WORKERS` to the value. Every such command also gets `RCF_GATE_CHECK=1` on every platform, so a project's own scripts can tell the gate runs them (`RCF_NESTED_SANDBOX` is separate and unchanged). |
| `short_name` | 1 to 24 lower-case letters and digits, unset by default. Names the project in the [item title](profiles.md#item-titles); without it, the repository name up to its first `_` or `-`. |
| `min_free_gb`, `max_worktrees` | Default 20 and 30. Whole numbers. |
| `required_tools` | Executables preflight must find: a list of names. |

## Bench key (`bench`)

For `rcf-bench`, `rcf-analyze` bench sessions and remote radio checks. The contract is in [Bench](bench.md).

```json
"bench": {
  "host_env": "FACTORY_BENCH_HOST",
  "jobs_env": "FACTORY_BENCH_JOBS",
  "checkouts_env": "FACTORY_BENCH_CHECKOUTS",
  "vm_env": "FACTORY_BENCH_VM",
  "libvirt_uri_env": "FACTORY_BENCH_LIBVIRT_URI",
  "agents": [{"id": "cli", "task": "Bench CLI agent"}],
  "agent_start_seconds": 600,
  "vm_tools": "tools/bench-vm.winget.yaml",
  "commands": [
    {"id": "capture-start", "argv": ["..."], "params": {"name": "^[a-z0-9-]{1,40}$"}, "timeout_seconds": 60},
    {"id": "capture-stop", "argv": ["..."], "timeout_seconds": 60}
  ],
  "max_steps": 20,
  "wait_seconds": 86400,
  "poll_seconds": 300,
  "lock_wait_seconds": 600,
  "queue_wait_seconds": 86400
}
```

| Key | Rule |
| --- | --- |
| `host_env` | Required. The name of the machine variable with the bench host's SSH alias. |
| `jobs_env` | Required. The name of the machine variable with the jobs folder on the bench host. |
| `checkouts_env` | Required when a command uses `{checkout}`, else optional. The name of the machine variable with the checkouts folder on the bench host. |
| `vm_env` | Optional. The name of the machine variable with the VM's libvirt domain name. `agents` needs it. |
| `libvirt_uri_env` | Optional. The name of the machine variable with the libvirt connection URI for `virsh`. |
| `agents` | Optional, needs `vm_env`. It lists the VM agents: 1 to 4 entries `{id, task}`. `id` is a lowercase letter, then at most 19 lowercase letters, digits or `-`, and unique. `task` is the name of that agent's Windows scheduled task: 1 to 100 characters of `[A-Za-z0-9 ._-]`, not starting or ending with a space. The example has one command agent (`cli`); the ids are the owner's choice, the plan agent sees only the ids. |
| `agent_task` | Refused: preflight stops with the replacement `agents: [{"id": "<id>", "task": "<your agent_task value>"}]`. Pick an id for the agent: jobs carry it, and the agent set up for that id claims only jobs with it. |
| `agent_start_seconds` | 60–3600 (default 600: the time for the VM to boot and the agent to start). |
| `vm_tools` | Optional, needs `agents`. It is the path, in the target repository, of a WinGet configuration file with pinned versions: the tools the VM needs for this project's jobs. Relative, `A-Z a-z 0-9 . _ - /` only, no `.` or `..` part. See [VM tools](bench.md#vm-tools). |
| `commands` | The only bench-host commands a batch may use. A batch step names a command by `id` and gives values for its `params`; each value must match its pattern. `{param}` in `argv` is replaced as a whole element or inside one element; nothing else is expanded. A command's `timeout_seconds` is 1–7200 (default 300). |
| `max_steps` | 1–100 (default 20): the most steps of a plan. |
| `wait_seconds` | 60–604800 (default 86400): the deadline of a VM job, from the approval. |
| `poll_seconds` | 10–3600 (default 300, at most `wait_seconds`): the time between two checks of a waiting batch. |
| `lock_wait_seconds` | 0–14400 (default 600; the wait of a radio check in `rcf-deliver` and of `dispatch` when the queue check did not take the lock). |
| `queue_wait_seconds` | 60–604800 (default 86400: how long a batch waits in the bench queue). |

Machine values are in [Machine settings](bench.md#machine-settings-archonenv).

### Bench commands

- `{job}` in `argv` is reserved: it is replaced by the absolute path of this run's job folder on the bench host, `<FACTORY_BENCH_JOBS>/<job id>`. A command that uses it declares nothing for it. A policy that declares a param named `job` is refused, and a plan cannot set it: the gate supplies it. The executable (`argv[0]`) cannot be `{job}`. The owner's text shows `{job}` as written.
- `{checkout}` in `argv` is reserved in the same way: it is replaced by the absolute path of the project's clone on the bench host. Before the first step, the gate brings that clone to the run's start commit, so neither the policy nor a plan needs a command for it ([Checkout](bench.md#checkout)). It needs `checkouts_env`. Example: `["git", "-C", "{checkout}", "rev-parse", "HEAD"]`. A command that needs the clone as its working folder can start with `env -C {checkout}`. Files that a command leaves in the clone are gone at the next update.
- Bench commands run on the bench host as the SSH user, without the factory's secrets (they never reach the bench host).

A project's policy holds no machine paths, so `{job}` is how a command reaches a folder the VM agent can see. Example: deliver a source checkout for a VM step through the bench host's own git credentials.

```json
{"id": "source-clone", "argv": ["git", "clone", "--no-checkout", "<repository URL>", "{job}/src"], "timeout_seconds": 600},
{"id": "source-checkout", "argv": ["git", "-C", "{job}/src", "checkout", "--detach", "{commit}"],
 "params": {"commit": "^[0-9a-f]{40}$"}, "timeout_seconds": 300}
```

The job folder is made before the before steps (see `dispatch` in [the `rcf-bench` workflow](bench.md#rcf-bench-workflow)), so what they put there stays. `collect` copies only the job protocol files (`CLAIMED`, `FAILED`, `RESULT.json`, `RESULTS.md`, `out/`); anything else the commands put in the folder stays on the bench host and goes with the folder in `finish`.

A bench command keeps a result file by writing it to the folder `{job}/out`, also in a batch without a VM step. The gate does not make `out/`: the command, or a step before it, must make it, for example with the argv `["mkdir", "-p", "{job}/out"]`. Without the folder, a command that writes a file in it fails, and `cp <file> {job}/out` makes a file named `out`, which is not counted as an output. In a batch with a VM step, `out/` belongs to the VM agent: a file there that `RESULT.json` does not list, or a subfolder, fails the check.

A radio in `radios` may add `"host_env": "FACTORY_BENCH_HOST"` and `"checkouts_env": "FACTORY_BENCH_CHECKOUTS"`. Its `port_env` then holds the port path on the bench host.

## Analyze key (`analyze`)

For `rcf-analyze`. The contract is in [Analysis](analyze.md).

```json
"analyze": {
  "data_env": "FACTORY_ANALYZE_DATA",
  "checks": [{"id": "decode", "argv": ["python3", "-m", "unittest"], "timeout_seconds": 600}],
  "coverage": {"argv": ["python3", "tools/coverage.py"], "timeout_seconds": 300},
  "rea_image": "ghcr.io/<owner>/<name>@sha256:<64 hex digits>",
  "max_hypotheses": 50,
  "docs_paths": ["docs/**"],
  "test_paths": ["tests/**"],
  "notes_path": "docs/RE_NOTES.md",
  "generated_paths": ["docs/INDEX.md"],
  "new_id": "U-{issue}{suffix}",
  "grading": {"C": {"min_files": 2, "kinds": [["app/**"], ["captures/**"]]}},
  "commit_grades": ["C", "E"],
  "max_open_questions": 3,
  "bench": true,
  "max_loops": 2,
  "publication": "local",
  "lock": "repository"
}
```

| Key | Rule |
| --- | --- |
| `data_env` | Required. The name of the machine variable that holds the data folder: an absolute path on the Archon host, outside the checkout, without `:` or `,`. The value is in `~/.archon/.env`, never in the policy. |
| `checks` | Required. The repository's checks as `{id, argv, timeout_seconds}`, with the rules of the policy's `checks` (argv arrays, no shell, 1–7200 s). They run on the real files: the gate sets the `data_env` variable for them. |
| `coverage` | Required. `{argv, timeout_seconds}`. Prints one JSON object `{"covered": int, "total": int}` on stdout, `0 <= covered <= total`. The run's measure: before (preflight), after each loop, and with the result's change. |
| `rea_image` | The rea-container image pinned by digest, `ghcr.io/<owner>/<name>@sha256:<64 hex>`. A tag without a digest is refused. The run never pulls: preflight checks that the image is on the machine (`podman image exists`). Exactly one of `rea_image` and `rea_image_env` is required. |
| `rea_image_env` | The name of a machine variable (A-Z, 0-9, `_`) that holds the image, with the same rules. Use it in a descriptor, which may not name a host. An error names the variable, never its value. |
| `max_hypotheses` | 1–200, default 50: valid hypotheses per lane and loop. |
| `docs_paths`, `test_paths` | Required. 1–20 globs inside the repository: the only paths the result commit may touch. They may not cover the policy file, `.claude/settings.json` or `.rcf-analyze/`. |
| `notes_path` | Exactly one of `notes_path` and `notes_dir` is required: the place where the result records each finding with its grade, location and evidence files ([Result](analyze.md#result)), because the static lane's `C` and `E` always carry a location. `notes_path` is one file path (no glob) inside `docs_paths`; every result adds to this file. |
| `notes_dir` | One folder (no glob, no trailing `/`) whose files are inside `docs_paths` (with `docs/**`, for example `docs/notes`; not under `.archon`, `.claude` or `.rcf-analyze`). Each result adds one new file `<notes_dir>/<question key>-<run id first 8>.md`; `docs_paths` must match every such name (a glob that matches only some of them can pass validation, and the result is then refused with `scope`). The question key is the issue number, or for a run from a message `q` and the first 8 hex digits of the SHA-256 of the message. Use it in a repository where several analyses run: two results then never touch the same notes file. `lock: "topic"` needs it. Moving an existing notes file into the folder is the repository's own one-time change. |
| `generated_paths` | Optional, default empty. At most 20 globs inside the repository, with no empty or `.` segment: files that only a tool writes. For a folder write `docs/index/**`. A result may not add, change or delete one, also inside `docs_paths` or `test_paths`. They may not cover `notes_path` or the files of `notes_dir`. See [Generated files](analyze.md#generated-files). |
| `new_id` | Optional. The template of a new item ID: 1–8 letters, an optional `-`, `_` or `.`, `{issue}`, an optional `-` or `_`, `{suffix}`, for example `U-{issue}{suffix}`. See [Item IDs](analyze.md#item-ids). Missing: item IDs are not checked. |
| `grading` | Optional. The repository's grading rules, per grade `C` and `E`: `{min_files, kinds}`. `min_files` (1–10, default 1): the evidence names at least that many different files. `kinds` (0–5 groups): each group is a list of 1–20 globs, relative to the data folder, and at least one evidence file must match a glob of each group. See [Grading](analyze.md#grading). Missing: `C` and `E` need one evidence file. |
| `commit_grades` | Optional. `["C"]` (default) or `["C", "E"]`: the grades the result may commit. |
| `max_open_questions` | 0–20, default 3: open questions per run (and per loop for the experiment plan). |
| `bench` | Optional. `true`: plan bench sessions for open questions of kind `capture` or `bench_change` (the bench work) with the repository's `bench` key ([bench.md](bench.md)), which must then be valid. Missing or `false`: no session. |
| `max_loops` | 1–5, default 2: analysis loops per run. |
| `publication` | `"local"` (default): the result commit stays on the run's branch. `"pull-request"`: the `publish` gate pushes it and opens a draft PR to the policy's `target_branch` on `target_remote` (default `main` on `origin`), and one analysis runs at a time per repository, or per topic with `lock` ([Publication](analyze.md#publication)). Any other value is a policy error. |
| `publication_ready` | `false` (default): the result PR stays a draft. `true`: after `publish` opens the PR, the `ready` node applies the ready rule to it, with the top-level `ci_checks` and `ci_wait_seconds`, and marks it ready only when the rule allows it ([Publication](analyze.md#publication)). It needs `publication: "pull-request"`. Anything but `true` or `false` is a policy error. |
| `lock` | `"repository"` (default): one analysis at a time per repository. `"topic"`: analyses of different scopes and questions run in parallel ([One analysis per topic](analyze.md#one-analysis-per-topic)). It needs `publication: "pull-request"`, `notes_dir` and `new_id`, and only makes sense when the repository also keeps its other records in files of their own, one per item; set `generated_paths` for the files a tool writes. Any other value is a policy error. |
| `ui_workflow` | Optional: admits [UI-workflow questions](analyze.md#ui-workflow-questions), `{evidence_env, result_path}`. `evidence_env` names the variable (A-Z, 0-9, `_`; not `data_env` and not a factory secret) of the UI evidence folder: an absolute folder outside the checkout, apart from the data folder, that holds manuals, screenshots and captures of the software's UI. `result_path` is one `.json` file path (no glob) outside `docs_paths`, `test_paths`, `generated_paths`, `.archon`, `.claude` and `.rcf-analyze`: the private file a UI-workflow result commits. |

The checks and the coverage check together may take at most 6900 s (the `verify` and `result-check` nodes allow 7200 s, minus the gate margin). They run under the gate's isolation: no device access unless the policy's `allow_device_access` is `true`, none of the factory's secrets. The policy's `deny_list_env` and `leak_allow_literals` apply to the leak filter of the lanes' observations and search notes and of the result.

`rcf.validate_policy` checks the key in any policy that has it, so `rcf-deliver` refuses a misspelled `analyze` key too.

## Triage

`rcf-triage` has no key of its own. The keys above decide which routes a repository allows ([how triage routes](intake.md#triage-with-factorytriage)):

| Route | The policy has |
| --- | --- |
| `deliver` | the delivery keys (`schema_version`, `checks`, `qa_allowed_executables`), valid as `rcf-deliver` reads them |
| `bench` | a valid [`bench` key](#bench-key-bench) |
| `analyze` | a valid [`analyze` key](#analyze-key-analyze) |

Triage reads the policy on the target branch, as `rcf-deliver` does. A policy that cannot be read allows no route; the issue goes to the owner with the policy's code. A proposed path that overlaps `protected_paths` sends the issue to the owner.

## See also

- [How it works](architecture.md)
- [Setup](setup.md)
- [Bench](bench.md), [Analysis](analyze.md), [Issue intake](intake.md)
- [Glossary](glossary.md)
