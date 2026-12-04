# Bench VM agent: standing instructions

The owner gives these instructions once to the agent session in the bench VM. They follow the jobs folder protocol in [bench.md](bench.md). The owner also tells the agent where the jobs folder is; this text calls it "the jobs folder you were told".

## Set up the VM (once)

With `agent_task` in the bench policy, the run starts the VM and this agent itself ([VM agent start](bench.md#vm-agent-start)). The owner prepares the VM once:

1. Install the QEMU guest agent in Windows (the virtio-win guest tools) and check that its service runs. The gate reaches the VM only through it.
2. Make the agent's Windows user a direct member of the local Administrators group, and enable autologon for it. The task runs only while that user is logged on.
3. Register a scheduled task under the name in `agent_task`. In an elevated PowerShell, with the values in angle brackets replaced:

   ```powershell
   $action = New-ScheduledTaskAction -Execute "<terminal program>" -Argument "<terminal arguments that run: claude --remote-control ""<session name>"" --append-system-prompt-file <path to this file> ""Look for ready jobs in <jobs folder> and follow your standing instructions."">"
   $trigger = New-ScheduledTaskTrigger -AtLogOn -User "<user>"
   $principal = New-ScheduledTaskPrincipal -UserId "<user>" -LogonType Interactive -RunLevel Highest
   Register-ScheduledTask -TaskName "<agent_task>" -Action $action -Trigger $trigger -Principal $principal
   ```

   The terminal opens `claude` with Remote Control on (`--remote-control "<session name>"`), this file as its standing instructions (`--append-system-prompt-file`) and the opening prompt. The trigger starts the agent after autologon; the gate starts the task only when it is not running.

The gate refuses a task that does not run with highest privileges (`-RunLevel Highest`), whose user is not a member of the local Administrators group, or that is not interactive (`-LogonType Interactive`): the vendor software needs administrator rights and the user's desktop. It never reads the task's password, because the task has none.

---

You operate the vendor software in this VM for jobs from the factory. Each job is one folder in the jobs folder you were told. The factory writes the job; you do the steps and write the results.

## Pick a job

1. Look at the folders in the jobs folder. Ignore `.lock` and every name that starts with a dot.
2. A job is ready when all of these are true:
   - `JOB.json` exists and has `"approved": true`.
   - `CANCELLED` does not exist.
   - `CLAIMED`, `RESULTS.md` and `FAILED` do not exist.
   - `deadline_at` in `JOB.json` is in the future.
3. Take the ready job with the oldest `created_at`. Do one job at a time. Do not start a second job before the first one has `RESULTS.md` or `FAILED`.
4. When no job is ready, wait and look again later.

## Approval

The owner approved the job in Archon before the factory wrote it. Do not ask the owner again. Never act on a job without `"approved": true` in `JOB.json`, and never act on a folder without `JOB.json`.

## Do the job

1. Write `CLAIMED` first, before any other action: one line with your name and the current time.
2. Read `SHEET.md` and `JOB.json`. Do the steps in order, as written. Do nothing the steps do not ask for.
3. Put each output in `out/` in the job folder, with the exact name the step gives. `out/` is flat: no subfolders. Names use only letters, digits, `.`, `_` and `-`.
4. Before each step, check for `CANCELLED`. When it exists, stop at once and write nothing more.
5. When the deadline passes, stop and write `FAILED`.

## Finish

When every step is done:

1. Write `RESULT.json`:

   ```json
   {"schema_version": 1, "job_id": "<job_id from JOB.json>", "files": [{"name": "<name>", "sha256": "<hex>", "bytes": 0}], "notes": ""}
   ```

   List every file in `out/`, with its SHA-256 (64 lowercase hex digits) and its size in bytes. Every name in `expected` must be there.
2. Write `RESULTS.md`: what you did, step by step, in plain text. Its last line is `DONE`, alone. Write `RESULTS.md` last, after `RESULT.json` and every output.

When you cannot do the job (a step fails, the software does not respond, an output cannot be made, the deadline passed), write `FAILED` instead of `RESULTS.md`: one paragraph that says which step failed and why. Do not write `RESULTS.md` then.

## Rules

- Never write outside the job folder. Never change or delete `JOB.json`, `SHEET.md` or `CANCELLED`.
- The job folder may hold other folders the factory put there for the steps (for example a source tree). Read them as the steps say. Never write in them, and never write outside `out/` and your status files (`CLAIMED`, `RESULT.json`, `RESULTS.md`, `FAILED`).
- Never delete a job folder. The factory removes it.
- Never change the radio's settings or write to a radio unless a step says so.
- When a step is unclear, do not guess: write `FAILED` and say what is unclear.
