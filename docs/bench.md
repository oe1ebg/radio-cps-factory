# Bench: remote radio host and VM agent

The radios and the vendor software are on a bench host with a Windows VM, not on the Archon host.
This page describes the machine settings, the job protocol, the lock, `rcf-bench` and remote radio checks.

**Contents**

- [Overview](#overview)
- [Machine settings (`~/.archon/.env`)](#machine-settings-archonenv)
- [Job signing key](#job-signing-key)
- [SSH (`.shared/remote.py`)](#ssh-sharedremotepy)
- [Jobs folder protocol](#jobs-folder-protocol)
- [One VM desktop: the bench lock](#one-vm-desktop-the-bench-lock)
- [Policy (`bench` key in `.archon/radio-cps-factory.json`)](#policy-bench-key-in-archonradio-cps-factoryjson)
- [Run a batch](#run-a-batch)
- [`rcf-bench` workflow](#rcf-bench-workflow)
- [VM agent start](#vm-agent-start)
- [VM tools](#vm-tools)
- [Remote radio checks in `rcf-deliver`](#remote-radio-checks-in-rcf-deliver)
- [Plan format](#plan-format)
- [Inputs](#inputs)
- [Checkout](#checkout)
- [Job state](#job-state)
- [See also](#see-also)

## Overview

- The radios and the vendor software are not on the Archon host.
- They are on a **bench host**: a Linux machine with the radios on USB and a Windows VM that runs the vendor software.
- A **VM agent** (a Claude session inside the VM) operates the vendor software.
- It is a **command agent**: Claude Code in a terminal that runs commands and builds, and operates a program's window through [mcp-windows](bench-agent.md#ui-tools-for-the-command-agent).
- A policy names one or several; each job names the one it needs.
- This document is the contract between the pack, the bench host and the VM agent.

Two parts of the pack use the bench:

- `rcf-bench`: one batch of bench work (captures, vendor-software actions, our own read/write tools) in an oracle repository. The owner approves the batch once in Archon.
- `rcf-deliver` radio checks: a radio may live on the bench host. The radio check then runs there, on the validated commit.

Nothing here names a host, a user, a path, a radio model or oracle content. Machine values are in `~/.archon/.env`; project values are in the repository's policy.

## Machine settings (`~/.archon/.env`)

| Variable | Value |
| --- | --- |
| `FACTORY_BENCH_HOST` | An SSH host alias from the Archon user's `~/.ssh/config`. Key login, no password. |
| `FACTORY_BENCH_JOBS` | Absolute path on the bench host of the jobs folder. The VM agent sees the same folder through a share. |
| `FACTORY_BENCH_CHECKOUTS` | Absolute path on the bench host of the folder with one clone per project: for the remote radio checks of `rcf-deliver`, and for the bench commands of a batch that use `{checkout}` ([Checkout](#checkout)). |
| `FACTORY_BENCH_VM` | The VM's libvirt domain name, optional. Preflight checks it is running when set; with `agents` it may also be shut off (the run starts it, see [VM agent start](#vm-agent-start)). |
| `FACTORY_BENCH_LIBVIRT_URI` | The libvirt connection URI for `virsh`, optional (for example `qemu:///system`). Set: every `virsh` call passes `-c <uri>`. A value that does not match `^[a-z+]+:///[A-Za-z0-9/_.-]*$` fails preflight. Unset: `virsh` uses its default connection. |
| `FACTORY_BENCH_VM_TOOLS_DIR` | A Windows folder in the VM that holds the fingerprints of applied VM tools files (for example `C:\BenchTools\applied`), optional. Needed when a policy has `vm_tools`. Letters, digits, `.`, `_`, `-` and `\` only, no spaces. The name is fixed (the policy does not name it). See [VM tools](#vm-tools). |
| `FACTORY_BENCH_JOB_KEY` | The path of the private key that signs every job for the VM agent. Needed for every batch with a VM step. An unencrypted ed25519 key, a regular file (not a link), mode 0600 or stricter. The name is fixed (the policy does not name it). See [Job signing key](#job-signing-key). |

A policy names these variables, never their values (`FACTORY_BENCH_VM_TOOLS_DIR` and `FACTORY_BENCH_JOB_KEY` are the exceptions: their names are fixed). The pack adds them to the secrets of gate-run commands. The read denials of the agents of `rcf-deliver`, `rcf-bench` and `rcf-analyze` also hold the job signing key.

- Archon reads `~/.archon/.env` only when a process starts.
- After you add or change a bench variable, restart `archon serve` and, in token mode, the `archon workflow wake --watch` job (`archon workflow schedule status` names it), while no run is active.
- A run that resumes after the approval runs in one of them.
- Without the restart, preflight passes (it runs in the CLI that started the run) and the first step after the approval fails with "The machine variable … is not set".

## Job signing key

- Anyone who can write the jobs folder could place a job there: the bench host's SSH user, an agent with SSH access to the bench host, a process in the VM that reaches the share.
- So `dispatch` signs each job with a key that only the factory holds, and the VM agent acts only on a job whose signature verifies against the factory's public key ([Check the job](bench-agent.md#check-the-job)).
- It is its own key, not the automation identity that signs commits: the VM trusts only this key, and each key is rotated on its own.

Create it once on the Archon host, in a folder outside every checkout:

```sh
ssh-keygen -t ed25519 -N '' -C rcf-bench-job -f <key path>
chmod 600 <key path>
```

Set `FACTORY_BENCH_JOB_KEY=<key path>` in `~/.archon/.env`, then restart `archon serve` and, in token mode, the wake watcher (above). Install the public key in the VM as the allowed signers file `<instruction folder>\rcf-bench-job.allowed_signers` ([bench-agent.md](bench-agent.md#local-instruction-folder)). Its one line is:

```sh
printf 'rcf-bench-job namespaces="rcf-bench-job" %s\n' "$(cat <key path>.pub)"
```

The line names the signer `rcf-bench-job` and allows the key only for the namespace `rcf-bench-job`.

Rotate: create a new key, add its line to the VM's allowed signers file next to the old one, point `FACTORY_BENCH_JOB_KEY` at the new key and restart. When no batch runs, remove the old line.

A missing or unusable key fails closed, and the owner learns it:

- in `preflight`, when the variable is set but the key is missing, a link, readable by others, encrypted or no key;
- in `plan-result`, before the approval, when a plan has a VM step and the variable is not set or the key is unusable: the run stops with the reason;
- in `dispatch`, when the key went away after `plan-result`: `dispatch` fails before it makes the job folder or runs a before step. `finish` releases the bench lock that the queue check took; a VM that `vm-start` started stays up.

A batch without a VM step never needs the key.

## SSH (`.shared/remote.py`)

- Every call is `ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes -o ForwardAgent=no -o ClearAllForwardings=yes <alias> -- <command>`.
- SSH hands the remote side one string. The module builds it from an argv array with `shlex.quote` for every element; callers pass argv only, never a shell string. An element with a NUL or newline is refused.
- Files go over the same connection: write by piping bytes into `cat > <quoted path>` (with `umask 077`), read a folder by `tar -C <dir> -cf - -- <names>`. Extraction on the Archon host uses `tarfile` with `filter="data"`, refuses links, absolute names and `..`, and enforces a size limit.
- Every call has a timeout. A failed connection is an error, never "nothing there".
- Output stored in artifacts is the remote command's output only, cut to a limit.

## Jobs folder protocol

One job is one folder `<FACTORY_BENCH_JOBS>/<job-id>/`. `job-id` is `<run id first 8>-<n>`, `[a-z0-9-]` only.

Files the **gate** writes (the VM agent never changes them):

- `JOB.json`: `{schema_version: 1, job_id, run_id, created_at, approved: true, approved_by, approved_at, steps: [...], expected: [...], deadline_at, agent, inputs}`.
  - `agent` is the id of the VM agent the job is for (see `agents` in the [bench key](policy.md#bench-key-bench)); it is left out only when the policy names no agent.
  - `steps` are the batch's VM steps, each `{n, text, outputs: [names], program, version, model, optional: [names]}`: `version` and `model` only with a vendor program, `optional` only when the step has optional outputs, `inputs` (names in `in/`) only when the step has inputs.
  - The job's `inputs` lists each file in `in/` as `{name, sha256, bytes}`, only when the plan has [inputs](#inputs).
  - `expected` lists the output names the job must deliver: every output that is not optional.
  - An optional output may be absent from `out/`.
- `SHEET.md`: the same steps in plain text for the VM agent, with the id of the agent the job is for and the rule to build and run in a local work folder, not on the share ([Work folder](bench-agent.md#work-folder)). With inputs it lists each name with its hash and size and the rule to [check them](bench-agent.md#check-the-inputs). Its first line is `# Job <job_id>`.
- `JOB.sig`: the SSH signature (`ssh-keygen -Y sign`, namespace `rcf-bench-job`) of the bytes of `JOB.json` followed directly by the bytes of `SHEET.md`, made with the [job signing key](#job-signing-key). The signed bytes hold `job_id`, `run_id`, the approval (`approved`, `approved_by`, `approved_at`) and `deadline_at`.
- `in/<name>`: the [input files](#inputs) of the VM steps, only when the plan has them. `in/` is then the gate's alone. The signature binds the files through their hashes in `JOB.json`. `collect` does not copy `in/` back; `finish` removes it with the job folder.
- `CANCELLED`: written when the run stops waiting (deadline, cancel, failure). The VM agent stops and writes nothing more.
- Other folders the bench commands put there for the steps, for example a source tree at `src/` (see `{job}` under [Bench commands](policy.md#bench-commands)). The VM agent reads them as the steps say. `collect` does not copy them. They are not signed: anyone who can write the share can change them before or during the job, and a step that builds or runs them runs what the share holds.

The gate writes the files of `in/`, then `SHEET.md`, then `JOB.sig`, then `JOB.json` last. `JOB.json` makes a folder a job for the VM agent, so the agent never sees a job of the gate without its signature.

Files the **VM agent** writes:

- `CLAIMED`: one line, the agent's name and the time. Written after the agent's check of the job and its replay marker (below), before any other action. A job that fails the check gets `FAILED` and never `CLAIMED`.
- `out/<name>`: the outputs, flat, names from `expected` or `[A-Za-z0-9._-]+`.
- `RESULT.json`: `{schema_version: 1, job_id, files: [{name, sha256, bytes}], notes}`.
- `RESULTS.md`: what was done, in plain text; its last line is `DONE`.
- or `FAILED`: one paragraph, why the job could not be done, or which part of the check failed.

The gate treats a job as done only when `RESULTS.md` ends with `DONE`, `RESULT.json` parses, lists every file in `out/`, every hash and size matches after the files are copied, and every name in `expected` is in `out/`. Anything else is a failed job with a reason.

- Before it acts on a job, the VM agent checks it ([Check the job](bench-agent.md#check-the-job)): it copies `JOB.json`, `SHEET.md` and `JOB.sig` to a local folder of its own that only administrators can write, and from then on reads the job only from those copies.
- The signature must verify against the factory's public key, `job_id` must be the folder's name (a job moved to another folder fails), the first line of `SHEET.md` must be `# Job <job_id>`, `approved` must be `true` and `deadline_at` in the future (a job replayed after its deadline fails).
- A job that fails the check gets `FAILED` with the reason, and the agent does nothing else with it.
- A job that passes is the agent's when its `agent` is the agent's id (a job without `agent` only when it is the only agent) and `CANCELLED` is absent.
- Before `CLAIMED`, the agent adds the job's `created_at` to a marker for the job id in the VM; a job whose `created_at` is in its marker is never done again, so a signed job copied back into its folder before its deadline is left alone.
- A resumed `dispatch` writes the job again with a new `created_at`, so the agent does that one.
- The marker is gone after the VM returns to a snapshot, and an elevated process in the VM can remove it.
- The agent does not ask the owner again: the approval is in Archon (owner decision).
- Outside the job folder it writes only its local folders ([Work folder](bench-agent.md#work-folder), [Check the job](bench-agent.md#check-the-job)) and never deletes gate files.

## One VM desktop: the bench lock

- Only one job may use the VM at a time, and a remote radio check must not run while a job uses the same radio.
- The lock is the folder `<FACTORY_BENCH_JOBS>/.lock` (made with `mkdir`, atomic) holding `owner.json` `{run_id, job_id, purpose, taken_at}`.
- The run that took it removes it in its last node.
- A lock whose owner run is no longer live on this Archon install (`archon workflow status`) is stale; the gate removes it and records that.
- A stale lock also cleans up the job of its owner: see [Stale lock and its job](#stale-lock-and-its-job).
- A radio check that finds the lock held by another live run waits up to `lock_wait_seconds`, then fails with the holder's run ID.
- A batch queues instead (below).

### Stale lock and its job

`archon workflow abandon` ends a run without running its `finish` node. A batch that was already dispatched then leaves its lock, and its job folder (`approved: true`, no `CANCELLED`), in the jobs folder. A VM agent with a matching id could still claim that job until its `deadline_at`. The lock and the queue ticket of the ended run are removed by the next gate that needs the bench. Now that gate also cleans the job:

- Every place that removes a stale lock does it: the queue check, `dispatch` and the radio check of `rcf-deliver`. A lock is stale only when its owner run has ended by `rcf.run_is_live`; an answer that is not clear counts as live and nothing is touched.
- The gate reads `job_id` from the stale lock's `owner.json`. When the field names a job folder (`[a-z0-9-]`, the rule of job ids, at most 100 characters), it writes `CANCELLED` in `<FACTORY_BENCH_JOBS>/<job_id>`, then removes the folder. A folder that is a link is not followed. No folder, or no `job_id` (a radio check or a queue entry): nothing to do.
- A `job_id` that is anything else (for example a path with `..`) is refused: no file is written or removed for it. The lock is removed as before.
- The run records it next to `lock.stale_removed` (and `queue_stale_removed`; `bench_lock_stale_removed` for a radio check): `bench_job_stale_removed` (the job ids cleaned), `bench_job_stale_failed` (job ids whose cleanup failed; the lock is already gone) and `bench_job_stale_refused` (a count). Each appears only when not empty. Nothing about the job's content is recorded.

### The bench queue

A batch does not poll for the lock. It takes a place in a queue and waits without a process, as long as `queue_wait_seconds` allows.

- **Ticket.** The first queue check of a batch writes the ticket `<FACTORY_BENCH_JOBS>/.queue/<time>-<run_id>.json` with `{run_id, created_at}`.
  - `<time>` is the UTC time of that check in the form `YYYYmmddTHHMMSSffffffZ`, so the names sort in arrival order.
  - The ticket's name and time are recorded in the run state before the ticket is written: a resume reuses them and never makes a second ticket, and it writes the same ticket again if it is gone.
  - Names in `.queue` that do not have this form are ignored.
- **Entry.** A batch enters the queue at its approval: `queue` is the first node after `approve`, before `vm-start`. The order of tickets is the order of approval, however long a VM takes to boot.
- **Order.** A batch takes the lock only when its ticket is the oldest live ticket and the lock is free. Then it removes its own ticket. The lock stays with the run until `finish`; `vm-start` runs under it, and `dispatch` takes it again as its holder, which does not wait.
- **Stale tickets.** The ticket of a run that has ended (`rcf.run_is_live`, as for a stale lock) is removed by the next batch that checks the queue. On doubt (an answer that is not clear) the ticket stays and counts. A lock of an ended run is removed as before.
- **Waiting.** While the batch waits, `queue-pause` is a durable wait (`wait: until`) to the next check, `poll_seconds` later and never after the limit. A bench host that does not answer counts as waiting.
- **Limit.** `queue_wait_seconds` (default 86400) after the first check, the check removes its own ticket and fails. The message names the run that holds the lock, or says the lock was not free in turn, and names the setting. Then start the batch again.
- **Notices** come with the first check and each time the position changes. They carry counts only (the number of runs ahead).
- **Radio checks do not queue.** An operator is at the bench during a radio check in `rcf-deliver`, so it takes the lock whenever the lock is free, ahead of waiting batches. A batch waits for the radio check as it waits for any other holder. A batch that is next in line takes the lock at its next check after the radio check ends.
- **Cleanup.** `finish` removes the run's ticket if it is still there (a failure, a cancel or a rejection while it waited) and releases the lock if the queue check took it before `dispatch` started, for example after a failed `vm-start`. A run that was abandoned skips `finish`; the next gate that removes its stale lock cleans its job ([Stale lock and its job](#stale-lock-and-its-job)).

  A job folder can also stay without a stale lock: `finish` reached the bench host and released the lock, but could not copy or remove the folder. (When the bench host does not answer, the lock stays too, and the next gate cleans the job with the [stale lock](#stale-lock-and-its-job).) So each gate that takes the lock (the queue check, `dispatch`, the radio check) then scans the jobs folder: one listing of at most 1000 names (more: nothing is touched) and one read of every `JOB.json`.

  Names that start with a dot are skipped. A folder is cleaned only when its name is a job id, equals `job_id` in its `JOB.json`, `run_id` is a run ID, the run is not this run, the folder is not the lock holder's job and `rcf.run_is_live` says the run has ended (never on doubt).

  The gate writes `CANCELLED` (not when `FAILED` is there or `RESULTS.md` ends with `DONE`), then removes the folder.

  The run records `bench_job_orphan_removed` (job ids), `bench_job_orphan_failed` (job ids), `bench_job_orphan_refused` (reason code to count: `name`, `no_job_file`, `unreadable`, `mismatch`, `bad_run`, `own`, `live`, `limit`) and `bench_job_orphan_scan_failed`, each only when not empty.

  A remote failure is recorded and never fails the gate. A scan makes two SSH calls, and three more for each folder it cleans.

## Policy (`bench` key in `.archon/radio-cps-factory.json`)

The `bench` key, with every setting, its default and its limits, is in [Project policy reference](policy.md#bench-key-bench).

## Run a batch

In an oracle repository whose policy has a `bench` key, with the bench variables in `~/.archon/.env` ([Machine settings](#machine-settings-archonenv)):

```sh
archon workflow run --workflow oe1ebg/radio-cps-factory:rcf-bench --project <project> --message "What to capture or find out"   # installed
archon workflow run --workflow rcf-bench --project <project> --message "What to capture or find out"                         # linked
archon workflow answer --ref REF --choose approve          # token mode: run the batch exactly as shown; reject stops the run
# REF is the wait's ref, as `archon workflow attention RUN_ID` lists it
```

In App mode, approve or reject the batch through `archon serve`: its Console or its API ([Continue a run](setup.md#continue-a-run)).

- A VM job is part of a batch: describe the work in the request. The plan agent writes the VM steps ([Plan format](#plan-format)).
- The run pauses once, for the owner's approval of the whole batch.
- With `agents` in the policy, it then starts the VM and the VM agent the batch needs when they are not running ([VM agent start](#vm-agent-start)).
- Then it waits for the VM agent without holding a process: a durable wait between status checks.
- The outputs, the command logs and the analysis stay in the run's artifacts (`archon workflow artifacts RUN_ID`); nothing is pushed.

## `rcf-bench` workflow

The diagram shows one `rcf-bench` batch with a VM step.
Each VM step of the plan names its `program` (with `version` and `model`) and its outputs, some of them `optional` ([Plan format](#plan-format)).

```mermaid
sequenceDiagram
  participant O as Owner
  participant G as Gates on the Archon host
  participant H as Bench host
  participant V as VM agent
  G->>G: preflight, denials,<br/>planning, plan-result
  G->>O: the ask, with batch.txt as its full detail
  O->>G: approve
  G->>H: queue: ticket, then the bench lock
  G->>H: vm-start: VM and agent task
  G->>H: dispatch: checkout at the start commit,<br/>before steps,<br/>approved input files,<br/>SHEET.md, JOB.sig, JOB.json
  V->>H: check the signed job,<br/>write CLAIMED
  V->>H: write out/, RESULT.json,<br/>RESULTS.md
  G->>H: vm-wait: status checks<br/>between durable waits
  G->>H: collect: after steps
  H-->>G: copy of the job files and outputs
  G->>G: analyse: read-only agent
  G->>H: finish: remove the job folder,<br/>release the lock
  Note over G,H: No push, no PR. The bench host gets job files,<br/>approved commands and input files, and the<br/>repository when a command uses the checkout
```

`rcf-bench/rcf-bench.yaml`, entrypoint `rcf-bench`. Runs in an oracle repository, one batch per run, in a worktree. Input: the request (what to capture or find out), as the run's message, or the optional input `issue` ([Issue intake](intake.md)).

The `request` gate node, after the read denials, gives the agents the request as `$request.output.request`. The gates are `.shared/bench_gates.py`; `rcf.py` hands every `bench_*` action to it.

1. `preflight`: Archon 0.19, the policy's `bench` key (only that key is checked), the machine variables it names, the [job signing key](#job-signing-key) when `FACTORY_BENCH_JOB_KEY` is set (it signs a test message), SSH reachable (`true`), jobs folder a writable folder, with `checkouts_env` also `git` on the bench host and a checkouts folder that is absent or writable, VM running when `vm_env` is set (`virsh domstate`, with `-c <uri>` when `libvirt_uri_env` is set; with `agents` the VM may be `running` or `shut off`, and any other state, such as `paused` or `crashed`, or a missing domain, is a problem), and that the `vm-wait` loop can hold `wait_seconds / poll_seconds` checks and the `queue` loop `queue_wait_seconds / poll_seconds` checks (each at most 10000 iterations, two spare).
   - Records the bench policy in the run state.
2. `denials` (always, also on every resume): the agents' read denials in the checkout's `.claude/settings.json`, as in `rcf-deliver`, plus `~/.ssh`.
3. `planning` (loop, at most 4 plans): `plan-start` opens a round, with the gate's problems after the first; `plan` (agent, `Read`, `Grep`, `Glob`, no network, no device) writes the batch as typed steps; `plan-check` checks it with `bench.plan_problems`, then that the lock wait, the update of the [checkout](#checkout) (1920 s, only when a command uses it), the before steps and the copies of the inputs fit `dispatch`, and the after steps and the copy fit `collect` and `finish`, then each [input](#inputs) against its root.
   - Problems go back to `plan`; after the fourth plan the gate stops.
   - A plan with no steps stops at once: the planner returns one when a fact the batch needs (a program, its version, the radio model) is missing, and names the fact in its summary.
4. `plan-result`: writes the whole batch in plain text to `batch.txt`, with every bench command's argv, every [input file](#inputs) with its hash, and the plan's digest, and builds the owner's [ask](architecture.md#ask-format): the step count, the digest, one sentence per step, and `Full detail: run artifact batch.txt`. When a command uses `{checkout}`, the ask and `batch.txt` name the full commit and say that the repository goes to the bench host ([Checkout](#checkout)). The owner reads `batch.txt` before approving; the approval binds to the plan's digest. A plan that did not pass ends the run. So does a plan with a VM step when the [job signing key](#job-signing-key) is not set or cannot sign: the owner sees the reason before the approval.
5. `approve` (wait, approval form): the owner's only approval.
6. `queue` (loop, only for an approved batch, directly after `approve`): `queue-check` checks the owner's answer against Archon's record on the first call, writes this run's ticket, drops tickets of ended runs, and takes the bench lock (purpose `batch`) when its ticket is the oldest and the lock is free (see [The bench queue](#the-bench-queue)).
   - While the batch waits, `queue-pause` is a durable wait to the next check, `poll_seconds` later.
   - At `queue_wait_seconds` the check fails and `vm-start` and `dispatch` do not run; `finish` and `result` do.
7. `vm-start` (only for an approved batch with a VM step, when the policy names a VM agent (`agents`); after `queue`, so under the bench lock): starts the VM, checks the fingerprint of the project's VM tools file when the policy has `vm_tools` ([VM tools](#vm-tools)), and starts the task of the agent the job is for and checks that task.
   - `plan-result` decides this from the checked plan and the policy (its output `vm_start`), never from an agent's output.
   - Details: [VM agent start](#vm-agent-start).
   - A failed `vm-start` stops the batch: `dispatch` does not run, `finish` and `result` do, and `finish` releases the lock.
   - The VM and the agent stay up when the run ends.
8. `dispatch`: checks the node's answer against Archon's record of it (`archon workflow get <run> --events`, event `wait_answered` of `approve`).
   - A rejection ends the run here; nothing runs on the bench host.
   - An approval takes the bench lock again (the queue check holds it, so this does not wait; `lock_wait_seconds` matters only when the queue check did not run), brings the project's clone to the run's start commit when any command uses `{checkout}` ([Checkout](#checkout)), makes the job folder when the plan has a VM step or any command uses `{job}`, runs the before steps and, when the plan has a VM step, writes the [inputs](#inputs) into `in/`, then `SHEET.md`, `JOB.sig`, then `JOB.json`.
   - On a resume after a failed `dispatch`, it first ends the job folder of the earlier attempt: it copies the files if `finish` did not, then removes the folder. When that fails, `dispatch` stops before it takes the lock, makes a folder or runs a step, and its message says how to go on (see `finish` below).
   - It reads every input again and signs the job before it makes the job folder or runs a before step; a key that cannot sign, or an input that changed since the approval, fails `dispatch` there, `finish` releases the lock, and a VM that `vm-start` started stays up.
   - A batch without a VM step and without `{job}` makes no folder.
   - With `{job}` and no VM step the folder starts empty and holds only what the commands put there. Files to keep go in the folder `{job}/out`. `dispatch` does not make `out/`: the command, or a step before it, must make it ([Bench commands](policy.md#bench-commands)).
   - `approved_by` is the name Archon recorded for the answer; when it recorded none (an answer from the CLI), it names the channel.
   - `approved_at` is the time of the answer.
   - The approval record is in the run's `approval.json`.
9. `vm-wait` (loop, only with a VM step): `vm-check` reads the job's status files (`bench.job_status`); while the job waits, `vm-pause` is a durable wait (`wait: until`) to the next check, `poll_seconds` later and never after the deadline.
   - Archon's `wait: duration_ms` takes no runtime value, so the gate computes the time.
   - A bench host that does not answer counts as waiting.
   - At the deadline (`wait_seconds` after the approval) the job is expired.
10. `collect`: runs the after steps (also for a failed or expired job, so they stop what a before step started), then, whenever the run has a job folder, copies `CLAIMED`, `FAILED`, `RESULT.json`, `RESULTS.md` and `out/` with its subfolders into the run's artifacts (`job/`).
    - With a VM step, it checks the outputs with `bench.verify_outputs`. `DONE` only when every step passed and every output matches.
    - Without a VM step, it copies and counts the files in `out/` but does not verify them. `DONE` when every step passed.
    - The copy is refused when `out/` holds a link or a special file, or when the files are larger than 2 GiB together.
11. `analyse` (agent, read-only, only after `DONE`): what the outputs show for the request.
12. `finish` (always): the after steps if `collect` did not run them and `dispatch` reached the first step, `CANCELLED` when a VM job is not done, a copy of what exists if `collect` did not make it, then the job folder, also one made only for `{job}` or left by a failed dispatch, and the run's queue ticket go and the lock is released (only while this run holds it); the agents' read denials go. A part that fails fails `finish`.
    - When the copy fails, `finish` fails and leaves the job folder on the bench host. It releases the lock only when the bench host answers.
    - The errors of `finish` and `result` then name the kept job folder and say that its files were not copied.
    - Each resume of the run tries the copy again. After a failed `dispatch`, the resumed `dispatch` does it, and starts no new attempt until the folder is copied and removed.
    - When the copy cannot work (a link in `out/`, or more than 2 GiB), remove the cause in the folder and resume.
    - When you can only copy the files by hand, keep your copy outside the run's `job/` folder: the next try of the copy deletes an incomplete `job/`. What comes next depends on the node that failed:
      - `dispatch`: remove the folder on the bench host, then resume. The run starts a new attempt.
      - `collect`: the run cannot go on, because a resumed `collect` needs the folder. End the run with `archon workflow abandon --run <run>`, then remove the folder on the bench host. Do not remove the folder of a run that you want to resume.
    - Resume the run or copy the files before another batch or a radio check takes the bench. When the lock was not released, the next gate that takes the bench removes the job folder, with or without `JOB.json` ([Stale lock and its job](#stale-lock-and-its-job)). When the lock was released, that gate removes only a folder with `JOB.json` ([The bench queue](#the-bench-queue), Cleanup); remove any other kept folder by hand.
13. `result`: writes the analysis into the run's artifacts (`analysis.json`, `report.md`) and decides. A batch without a result (stopped at the plan, rejected, failed, expired) ends the run cancelled with the reason.

### Read the result

The run state is the native state document `rcf/bench/<run id>`. Read the artifacts with `archon workflow artifacts RUN_ID`; `report.md` and `analysis.json` hold the analysis.

The run's artifacts hold the plans (`plans/<n>.json`, `plan.json`), `batch.txt`, `approval.json`, `job.json`, the command logs (`commands/<step>-<id>.log`), the copy of the job folder (`job/`), `vm-start.json`, `collect.json`, `vm-status.json`, `finish.json`, and the analysis.

A resumed `dispatch` after a failed attempt starts again from a clean record and keeps the earlier copy as `job-attempt-<n>/`.

A bench run pushes nothing and opens no PR.
What it sends to the bench host: its queue ticket and the lock, the job files (`JOB.json`, `SHEET.md`, `JOB.sig`), the approved bench commands and the [input files](#inputs) the owner approved, and for a batch that uses `{checkout}` the repository at the run's start commit ([Checkout](#checkout)). The VM agent reads the job there ([Inputs](#inputs) says who removes the input files).

Node outputs and notices carry states, counts, step numbers and command ids, never the output of a bench command or a file of the job. Outputs are oracle content.

## VM agent start

With `agents` in the policy, the run starts the VM and the VM agent itself: the task of the agent the job names, and no other. The VM agent must run as administrator: the vendor software often fails to start without it. The gate checks this; it never trusts the agent's word.

- Inside the VM, the owner registers a Windows scheduled task once ([bench-agent.md](bench-agent.md), "Set up the VM").
- A command agent's task starts Claude Code in a terminal with the standing instructions as its first prompt and Remote Control on.
- Each agent has its own task; `vm-start` reads and starts only the task of the agent the job names.
- The task runs with the highest privileges and only when the user is logged on (interactive logon; the VM uses autologon).
- The pack holds no Windows password and runs no network service in Windows.

`vm-start` (gate action `bench_vm_start`) talks to the VM through the QEMU guest agent: `virsh [-c <uri>] qemu-agent-command <domain> '<json>'` over SSH on the bench host. It checks the owner's approval against Archon's record first, as `dispatch` does. Then:

1. Reads the domain state (`virsh domstate`). `shut off`: `virsh start`. `running`: goes on. Any other state fails. When `virsh start` fails, the gate reads the state again and goes on if the domain is `running`.
2. Pings the guest agent (`guest-ping`) every 5 seconds until it answers.
3. Reads the task through the guest agent: `guest-exec` of Windows PowerShell with `-NoProfile -NonInteractive -Command <script>`, then `guest-exec-status` until the command exits.
   - The script prints the task's `State`, `Principal.RunLevel` and `Principal.LogonType` as enum names, and `Admin`: whether the task's user is a member of the local Administrators group (by its well-known SID `S-1-5-32-544`), in one JSON object.
   - It never reads `schtasks` text, so the guest's language does not matter.
   - While this run has just started the VM, a failed read is tried again (the Task Scheduler may not be ready), within the deadline.
4. Fails unless `RunLevel` is `Highest`, `Admin` is true and `LogonType` is `Interactive`.
   - Highest privileges elevate only an administrator: for another user the task would run without administrator rights.
   - Membership through a nested or domain group does not count; make the user a direct member.
   - A missing or disabled task fails too.
   - The gate checks that the task runs elevated and is running; it does not check that a session inside the terminal is working.
   - The message names the setting and the rule.
5. `State` `Running`: done, the agent was already started. Otherwise runs `Start-ScheduledTask` and reads the state every 5 seconds until it is `Running`. When it is not running at the deadline, the run fails with a hint to check that autologon is set up, because the task runs only when its user is logged on.

All steps share one deadline: `agent_start_seconds` from the start of the node. The calls are argv arrays; the guest agent's JSON is built with `json.dumps` and passed as one argument.

The task name matches `[A-Za-z0-9 ._-]` only, so it is safe inside single quotes in the script; the gate checks it again before it builds the script. Every answer that is not what the gate expects fails closed, with a short reason and none of the guest's output.

- `vm-start.json` in the run's artifacts holds `agent` (the id), `vm_started` (this run started the domain), `agent_started`, `run_level`, `logon_type` and `seconds`.
- Nothing else of the guest's output is stored.
- The notice carries states only.
- The step is idempotent: the VM and the agent stay up when the run ends, and the next batch finds them and starts nothing.
- `vm-start` runs after the batch took the bench lock, so the VM's start time does not change the order of approval.
- The lock is held while the VM boots, up to `agent_start_seconds`; `finish` releases it also when the start fails.

## VM tools

The project names the tools its bench jobs need (`vm_tools` in the policy); the VM holds them; `vm-start` checks, and never installs. An install during a job would be slow and needs administrator rights and network access.

**Fingerprint.** The helper `tools/bench_vm_tools.py` applies a tools file to the VM ([bench-agent.md](bench-agent.md#tools-for-the-build-vm-tools)). Only when the apply succeeds, it writes the file `<sha256>.applied` (lowercase hex of the file's SHA256) in the VM folder `FACTORY_BENCH_VM_TOOLS_DIR`. One VM can serve several projects: each applied file has its own fingerprint file.

**Gate.** With `vm_tools` in the policy, `vm-start` (before it starts the VM) computes the SHA256 of that file in the checkout the run uses.

After the guest agent answers, and before it reads or starts the agent task, it asks the guest through one read-only PowerShell call (`Test-Path`) whether `<FACTORY_BENCH_VM_TOOLS_DIR>\<sha256>.applied` exists. Without `vm_tools`, nothing is checked.

The step fails closed, and the batch stops before `dispatch`, when:

- the file is missing or is not a regular file in the checkout;
- `FACTORY_BENCH_VM_TOOLS_DIR` is not set, or is not a plain Windows folder;
- the guest agent gives no clear answer (an error, or anything but present or absent);
- the fingerprint is missing: the file changed since it was applied, or it was never applied.

The last message names the fingerprint file and the step to run: `python3 tools/bench_vm_tools.py <the vm_tools file in the target checkout>`. Then start the batch again. Messages carry the file path of the policy, the fingerprint name and the setting's name, never the setting's value.

## Remote radio checks in `rcf-deliver`

A radio with `host_env` is on the bench host. The radio session is the same as for a local radio: the specification plans it, the rounds validate the candidate first, the operator approves at the bench. The session text says that the radio is on the bench host. The `radio` gate then:

1. takes the bench lock (purpose `radio-check`, holder this run, `job_id` null).
   - It waits up to the `bench` key's `lock_wait_seconds` and does not queue (see [The bench queue](#the-bench-queue)); the radio's `lock_wait_seconds` applies only to local radios.
   - A lock of a run that is no longer live is removed and its run ID recorded as `bench_lock_stale_removed` in `radio.json`.
   - The gate releases the lock when it ends, also after a failure; a release that fails is recorded as `bench_lock_released: false` (the next run removes the stale lock).
2. checks the bench host: SSH answers, `bwrap` exists and can build the isolation, coreutils `timeout` takes `--kill-after`, the port path exists. A host without `bwrap` or `timeout` fails closed.
3. brings the validated commit to `<checkouts>/<project>`: a git bundle of the checkout's `HEAD` goes over the SSH connection (`remote.write_file`), the clone fetches it into `refs/rcf/check` (`git init` on first use), the gate checks that the ref is exactly the verdict's commit, then `git checkout --detach --force <sha>` and `git clean -ffdx`.
   - The bundle is removed.
   - Git runs there with hooks and file monitors off.
   - `<project>` is the target repository's name and a short hash of its remote URL.
4. runs each check's `argv` in the clone under `timeout --kill-after=30 <timeout_seconds> bwrap --die-with-parent --bind / / --dev /dev` with only the port bound (its real path and the configured path, as on a Linux Archon host).
   - `timeout` runs outside the sandbox: it also bounds the sandbox setup, and it ends the check on the bench host at its own timeout even when the gate was killed and nobody waits for the SSH call.
   - Exit 124 or 137 counts as timed out.
   - `{port}` is the port path on the bench host; `{out}` is a new folder next to the clone.
   - The check gets the SSH user's environment on the bench host; the factory's secrets never reach it.
5. copies each check's `{out}` folder back into the run's artifacts (`rounds/<n>/radio/<check>/`, at most 256 MiB, with the `remote.fetch` rules) and writes its log there as for a local check. Each check records `host: true`, and so does `radio.json`. Then it removes the output folder on the bench host.
6. fails the session when a check left changes in the clone.

Steps 1 to 3 happen before the session is recorded: a lock held by another live run, an unreachable host or a missing `bwrap` blocks the session, and the operator may try again. Problems name variables and rules, never their values.

The radio node's time budget (`validate_node_timeouts`) reserves, per bench host variable, the bench lock wait and 2435 s for the remote steps (lock, probe, bundle, sync, cleanup), and per remote check 300 s on top of its timeout (kill delay, copy-back, cleanup). A policy that does not fit is refused.

Machine variables: a radio's `host_env` and `checkouts_env`, and the `bench` key's `jobs_env` (the lock). The specification gate checks them, with the port variable, for the radios the order uses. Preflight probes each bench host whose `host_env` is set: SSH (`true`) and `bwrap`.

`rcf.run_is_live(run_id)` decides whether a lock is stale. It runs `archon workflow get <run-id> --json` (read-only). Only `completed`, `failed` and `cancelled`, or `not_found` for that run ID, count as ended. Anything else counts as live: another state, an answer of another form, an archon that does not run. A lock is never broken on doubt.

Limits: when the gate is killed (SIGKILL, so it cannot wait), its run ends as failed and its lock reads as stale, but the orphaned check keeps running on the bench host until its own timeout, plus at most 30 s. A run that takes the lock in that time can meet it on the radio. Liveness assumes one Archon install per bench host: a lock of a run another install owns reads as `not_found` here, and so as stale.

## Plan format

The `plan` agent writes the batch as JSON. `plan-gate` checks it with `bench.plan_problems` (`.shared/bench.py`).

```json
{
  "summary": "One paragraph for the owner: what the batch captures or finds out.",
  "steps": [
    {"kind": "command", "id": "capture-start", "params": {"name": "read-1"}, "phase": "before"},
    {"kind": "vm", "agent": "cli", "text": "Read the radio in the vendor software and save the image. Export the zone list when the radio has zones.",
     "program": "Example CPS", "version": "1.0", "model": "Example-1", "outputs": ["read-1.img", "zones-1.csv"], "optional": ["zones-1.csv"], "inputs": ["defaults/factory.dat"]},
    {"kind": "command", "id": "capture-stop", "params": {}, "phase": "after"}
  ]
}
```

- `summary` is optional, at most 2000 characters.
- A `command` step names a bench command by `id` and gives a value for every one of its `params`, and no other. Each value matches its pattern in full, has at most 200 characters and no NUL or line break. `phase` is `before` (runs at `dispatch`) or `after` (runs at `collect`). Every `before` step comes before the first VM step; every `after` step comes after the last VM step.
- A `vm` step has `agent`: the id of the VM agent that does it, from the policy's `agents`.
  - It may be left out when the policy has one agent; with several it is required.
  - A policy without `agents` accepts no `agent`.
  - All `vm` steps of one plan name the same agent: a batch is one job for one agent, so work for two agents goes in two batches.
  - It has `text` (at most 4000 characters) for the VM agent and `outputs`: the file names it delivers in `out/`.
  - Names are 1 to 100 characters of `[A-Za-z0-9._-]`, not `.` or `..`, and unique across the plan.
  - `outputs` may be empty.
- A `vm` step has `program`: the vendor program it drives, with `version` (the program's version) and `model` (the radio model), each 1 to 100 characters on one line.
  - A step that drives no vendor program (a build, a script, a command) has `program: "none"` and no `version` or `model`.
  - A step without `program` is refused, so the facts cannot be left out by omission.
  - The planner never guesses one: when the request and the repository do not give it, it returns `steps: []`, and the gate stops.
- `optional` (in a `vm` step) names outputs of that step that it makes only in some cases. Each is one of the step's `outputs`, at most once. A step whose every output is optional is refused: it needs at least one required output, for example a note of what it found. Optional outputs are not in `JOB.json` `expected`, so `collect` accepts the job without them.
- `inputs` (in a `vm` step) names files the step needs: see [Inputs](#inputs).
- A plan has at most `max_steps` steps. A plan without a VM step is bench-host work only: no job goes to the VM agent, and the run does not wait.
- In a command's `argv`, only `{name}` with a lowercase name is a placeholder, and every placeholder must be a declared param, except the reserved `{job}` and `{checkout}`, which the gate fills (a plan cannot give them). Other braces are literal text. The executable (`argv[0]`) is fixed.
- Problems name the step number, the command id and the param name, never the value.

`JOB.json` holds only the VM steps, numbered from 1, and the job's `agent`. The command steps stay with the gate. The batch text (`batch.txt`, the full detail of the owner's [ask](architecture.md#ask-format)) names the agent in front of each VM step, its program line, and marks optional outputs.

The defaults and limits of `max_steps` and the other settings are in [Bench key](policy.md#bench-key-bench).

## Inputs

A VM step may need a file it cannot make itself, for example a factory-default settings file for a vendor program that cannot create a new one. `"inputs": ["<path>", ...]` names such files. Each file goes unfiltered from the Archon host to the bench host and the VM. `finish` removes it with the job folder on the bench host. The VM agent removes its local copies ([Work folder](bench-agent.md#work-folder)); no gate can check that.

**Roots.** A path is relative to one of two roots, and the gate looks it up in both:

- the run's data folder: a file of the run's manifest. Only an `rcf-analyze` [session](analyze.md#sessions) has this root; `rcf-bench` has no data folder. The manifest is the run's at the session's plan check, with the outputs of earlier sessions.
- the repository: a file tracked at the run's commit (`HEAD` when the run, or the session, starts). The content is the committed one (the git blob), never the working file.

A path that names a file in both roots is refused, and so is one in neither.

**Rules** (`plan-check`; a problem names a path only when the path itself is acceptable, and never file content):

- A relative path of at most 300 printable characters with `/` between its parts: no `\`, no leading `/`, no empty, `.` or `..` part.
- Not a symbolic link, and for the data folder not reached through one. A folder is not an input.
- The name in `in/` is the last part of the path: 1 to 100 characters of `[A-Za-z0-9._-]`, not ending in `.`, not a Windows device name (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`, with or without an extension). Two different paths whose names differ only in case are refused, and so are names `x` and `.x.partial` together: the transfer's temporary file for `x` would remove the other. The same path in several steps is one file; twice in one step is refused. The gate never renames a file.
- At most 5 different files per plan, 10 MiB each, 20 MiB together. `dispatch` may use 300 seconds for each of the two transfers of a file (write and read back); the plan's time budget counts them.

**What binds the content.** `plan-check` records each input as `{path, root, name, sha256, bytes}` in the run's state. The batch text (`batch.txt`) lists path, root, size and SHA-256, and the approval binds to the plan's digest, so it covers that content.

`dispatch` reads each file again before it takes the lock or runs a before step; a changed file fails it. After the before steps it makes `{job}/in` (a before step that made `in` itself fails `dispatch`), writes each file with the same transfer as the job files, reads it back and compares the hash. A mismatch fails `dispatch` before `JOB.json` exists, so the job is never ready.

`JOB.json`, which is signed, holds each name, hash and size, and the VM agent [checks them](bench-agent.md#check-the-inputs) before use.

**Where the names appear.** Source paths stay on the Archon host (plans, problems, the run's state, `batch.txt`, the approval text). `JOB.json` and `SHEET.md` hold the names in `in/`. Notices carry the number of inputs only.

## Checkout

A bench command that needs the project's files on the bench host names `{checkout}` in its `argv` ([Bench commands](policy.md#bench-commands)). `{checkout}` is the project's clone, `<FACTORY_BENCH_CHECKOUTS>/<project>`. It is the clone of the [remote radio checks](#remote-radio-checks-in-rcf-deliver) when both name the same folder; each brings it to its own commit under the bench lock.

- **When.** `dispatch` updates the clone after it has the bench lock and before it makes the job folder or runs a step. The plan has no part in it: a batch needs no step that updates the clone.
- **Which commit.** The run's start commit: `HEAD` when the run, or the `rcf-analyze` session, starts. The ask and `batch.txt` name it, and the run's state records it under `checkout`.
- **What goes to the bench host.** A git bundle of that commit with its history, unfiltered, over the SSH connection. The commit needs no push before. It does not go to the VM.
- **How.** The same steps as for a radio check: the clone fetches the bundle (`git init` on first use), the gate checks that it received exactly that commit, then `git checkout --detach --force` and `git clean -ffdx`. Everything else in the clone goes, ignored files too, for example a tool environment that an earlier command built there.
- **A failure.** `dispatch` stops with the commit and the reason. No bench command has run, and `finish` runs no after step. A resumed `dispatch` updates the clone again. A VM that `vm-start` started stays up.
- **Afterwards.** The clone stays on the bench host.

A batch without `{checkout}` sends no repository and changes no clone.

## Job state

`vm-wait` reads `CANCELLED`, `FAILED`, `RESULTS.md` and `CLAIMED` (`bench.job_status`), in this order:

1. `CANCELLED` exists: cancelled.
2. `FAILED` exists: failed, also when `RESULTS.md` ends with `DONE`.
3. `RESULTS.md` ends with `DONE` (its last non-empty line): done, but failed when `CLAIMED` is missing or `RESULTS.md` is not UTF-8.
4. `CLAIMED` exists: claimed. Otherwise: waiting.

The reason names files and rules, never their content.

## See also

- [VM agent setup and instructions](bench-agent.md)
- [Bench key](policy.md#bench-key-bench)
- [Setup](setup.md)
- [Analysis sessions](analyze.md#sessions)
- [Physical radio](architecture.md#physical-radio)
- [Glossary](glossary.md)
