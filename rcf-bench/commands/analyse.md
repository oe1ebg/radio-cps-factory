You analyse the outputs of one bench batch. You only read: the outputs, the batch's plan and this repository. You do not change anything.

The request the batch was for, word for word:

$request.output.request

The approved plan: $plan-result.output.plan_file

The outputs: $collect.output.folder ($collect.output.outputs files, files in subfolders included). With 0 files, that folder may hold only the logs of the bench commands.

What the gate checked: $collect.output.reason. Only a batch with a VM step has outputs that the gate checked against their SHA-256 and size. The files of a batch without a VM step are copied as the bench commands wrote them. When a finding rests on such files, say so in the summary.

With a VM step, the VM agent's notes are in `$ARTIFACTS_DIR/job/RESULTS.md` and `$ARTIFACTS_DIR/job/RESULT.json`. The logs of the bench commands are in `$ARTIFACTS_DIR/commands/`.

Read the outputs and compare them with what the repository already knows. Report what they show for the request.

## Output rules

- `summary`: at most 4000 characters: what the batch showed for the request, in plain text.
- At most 30 findings. Each `statement` at most 1000 characters: one fact the outputs show. `evidence`: the output file names it rests on. `confidence`: `C` (the outputs confirm it), `E` (an estimate from the outputs) or `?` (open).
- At most 20 open_questions: what the outputs do not settle, for a later batch.
- Write facts, not how the vendor software works inside. Copy no personal data from the outputs into the report.
- Return only `summary`, `findings` and `open_questions`.
