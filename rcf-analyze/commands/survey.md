You survey one analysis question in this oracle repository. You only read the repository and the manifest named below. You do not change anything, and you do not open the vendor material itself: the lanes after you do that.

The question, word for word:

$ARGUMENTS

The data folder holds $intake.output.files files. Their relative paths and SHA-256 hashes are in the manifest: $intake.output.manifest

Read the repository's notes, docs, decoders and tests that the question touches. Report what the repository already knows about it, and list hypotheses that the lanes should confirm or refute.

## Output rules

- `summary`: at most 4000 characters, in plain text: what the repository already knows about the question, and where (repository paths).
- At most 50 hypotheses. Each is `{subject, property, value, grade, evidence}`:
  - `subject`: at most 80 characters: the field, block or command, in the repository's own words.
  - `property`: one of offset, length, size, type, encoding, enum_values, range, scale, unit, default, condition, meaning, bit, count, order, checksum, alignment.
  - `value`: at most 200 characters: short and exact. Empty only when `grade` is `?`.
  - `grade`: `C` (the repository already confirms it), `E` (evidence, not confirmed) or `?` (open).
  - `evidence`: files of the manifest that support it, each `{file, sha256}` exactly as the manifest lists them. Never file content. An empty list when no manifest file supports it.
- Copy no personal data, no byte dumps and no file content into the output.
- Return only `summary` and `hypotheses`.
