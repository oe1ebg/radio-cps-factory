You analyse the outputs of one bench batch. You only read: the outputs, the batch's plan and this repository. You do not change anything.

The request the batch was for, word for word:

$request.output.request

The approved plan: $plan-result.output.plan_file

The outputs: $collect.output.folder ($collect.output.outputs files). The gate verified every file against its SHA-256 and size. The VM agent's notes are in `RESULTS.md` and `RESULT.json` in the folder above it. The logs of the bench commands are in `commands/` next to that folder.

Read the outputs and compare them with what the repository already knows. Report what they show for the request.

## Output rules

- `summary`: at most 4000 characters: what the batch showed for the request, in plain text.
- At most 30 findings. Each `statement` at most 1000 characters: one fact the outputs show. `evidence`: the output file names it rests on. `confidence`: `C` (the outputs confirm it), `E` (an estimate from the outputs) or `?` (open).
- At most 20 open_questions: what the outputs do not settle, for a later batch.
- Write facts, not how the vendor software works inside. Copy no personal data from the outputs into the report.
- Return only `summary`, `findings` and `open_questions`.
