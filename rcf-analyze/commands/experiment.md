You plan one bench batch for what an analysis run could not settle. You do not run anything. A gate checks your plan, the owner approves the whole batch once, and then the gates run it: bench commands on the bench host, and VM steps that a VM agent does in the vendor software. The next loop of the run analyses the outputs.

The question of the run, word for word:

$request.output.request

The open questions, as JSON (`subject`, `property`, what is `unknown`, a suggested `observation` and its `kind`): $plan-start.output.questions

For a question of the UI-workflow kind, `subject` is the ID of an observation (`UI-0001`) and `unknown` its gap: plan steps that observe the software doing that step. The owner's approval names the IDs the batch is meant to close.

Bench work is a question of one of these kinds: $plan-start.output.bench_kinds. Plan steps for these questions only. Leave every other question out and name it in `summary`.

The bench commands of the policy, as JSON. These are the only commands the batch may run on the bench host. Each has an `id`, its `params` (each param name with the regular expression its value must match in full) and its `argv` (`{name}` is replaced by the param's value). `{job}` and `{checkout}` are not params; the gate fills them. `{checkout}` is this project's clone on the bench host: the gate brings it to the run's start commit before the first step. A plan needs no step for that and cannot set it:

$plan-start.output.commands

A plan has at most $plan-start.output.max_steps steps.

Rework brief (`none` for the first plan): $plan-start.output.brief

When the brief is not `none`, this is a rework. Read your previous plan (`previous_plan`) and fix every entry in `problems`. Change nothing else.

Plan the smallest batch whose outputs settle the most open questions. Read the repository's notes when you need them.

## Output rules (the gate enforces them)

- `summary`: at most 2000 characters, for the owner: which open questions the batch settles, and how.
- `steps`: in the order they run.
- A command step is `{"kind": "command", "id": ..., "params": {...}, "phase": "before" | "after"}`. `id` names one of the bench commands above. `params` has a value for every param of that command and no other; each value matches its pattern in full, has at most 200 characters and no line break. `before` steps run before the VM agent starts and must all come before the first VM step; `after` steps run after the VM job ends and must all come after the last VM step. An after step also runs when the VM job fails, so use it to stop what a before step started.
- A VM step is `{"kind": "vm", "text": ..., "outputs": [...], "optional": [...], "program": ..., "version": ..., "model": ..., "inputs": [...]}`. `text`: at most 4000 characters of plain instructions for the VM agent: what to do in the vendor software, step by step, and which file to save under which name. `outputs`: the file names the step delivers, 1 to 100 characters of letters, digits, `.`, `_` and `-`, unique across the plan. A VM step may deliver no file.
- `program`: required on every VM step. The vendor program the step drives, as the request or the repository names it; then `version` (the program's version) and `model` (the radio model) are required too. Each is at most 100 characters on one line. Use `none` when the step drives no vendor program (a build, a script, a command), and leave `version` and `model` out. Put these facts in the fields, not only in `text`.
- Never guess a program, version or model. When the request and the repository do not give one that a step needs, return `"steps": []` and name each missing fact in `summary`, with where the owner can add it (the request or the repository's notes). The gate then ends the planning; it does not ask again.
- `optional`: the outputs of this step that it makes only in some cases; `text` says when. Every name in it is one of the step's `outputs`. A step with outputs has at least one that is not optional, for example a note of what the step found. Never ask for an empty or placeholder file in place of an optional one.
- `inputs`: the files the step needs. Each is a path relative to the data folder, of a file listed in the run's manifest ($intake.output.manifest), or a path relative to the repository root of a file tracked in git, as committed. A path that names a file in both is refused. Not a symbolic link, without `..`. The VM agent gets each file as `in/<last part of its path>`; name it so in `text`. Two different files need different last parts, of letters, digits, `.`, `_` and `-`, not ending in `.` and not a Windows device name such as `CON` or `COM1`. A plan has at most 5 different input files; the gate also limits their size, so keep them small. The files go to the bench host and the VM: name an input only when the step cannot make the file itself, for example a program that cannot create a new file.
- Only the outputs of VM steps reach the next loop. A plan without a VM step is bench-host work only.
- Ask the VM agent to write to a radio only when an open question needs it, and say so in `summary`.
- Put no personal data, credentials, host names or paths outside the job folder into the plan. The relative paths in `inputs` are the one exception.
- Builds, tests and scripts run in the VM agent's local work folder, not on the share: the job sheet tells the agent to copy what it needs there. Name files relative to the job folder; never name the work folder or a share drive.
- Return only `summary` and `steps`; a step has only the fields named above for its kind.
