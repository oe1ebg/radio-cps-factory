You survey one analysis question in this oracle repository. You only read the repository and the manifest named below. You do not change anything, and you do not open the vendor material itself: the lanes after you do that.

The question, word for word:

$request.output.request

The data folder holds $intake.output.files files. Their relative paths and SHA-256 hashes are in the manifest: $intake.output.manifest

The question's kind is `$request.output.kind`. For `ui-workflow` (how the programming software behaves for the operator), report in `summary` what the repository already records about it, and return `[]` for `subjects`, `hypotheses` and `scope`: the UI lane records observations, not hypotheses.

Read the repository's notes, docs, decoders and tests that the question touches. Report what the repository already knows about it, name the data files the question applies to, and list hypotheses that the lanes should confirm or refute.

## Output rules

- `summary`: at most 4000 characters, in plain text: what the repository already knows about the question, and where (repository paths).
- `subjects`: at most 100 names, each at most 80 characters on one line: every field, block and command the question touches, in the repository's own words. Both lanes use these names for their findings, so give one name to each thing, also to a thing you have no hypothesis about (for example each bit of a flag field). Use the same names in your hypotheses.
- At most 50 hypotheses. Each is `{subject, property, value, grade, evidence}`:
  - `subject`: at most 80 characters: the field, block or command, in the repository's own words.
  - `property`: one of offset, length, size, type, encoding, enum_values, range, scale, unit, default, condition, meaning, bit, count, order, checksum, alignment.
  - `value`: at most 200 characters: short and exact. Empty only when `grade` is `?`.
  - `grade`: `C` (the repository already confirms it), `E` (evidence, not confirmed) or `?` (open).
  - `evidence`: files of the manifest that support it, each `{file, sha256}` exactly as the manifest lists them. Never file content. An empty list when no manifest file supports it.
- `scope`: at most 200 entries: the data files the question applies to, each a relative path exactly as the manifest lists it, or a folder of the manifest ending in `/`. The lanes analyse these first. When the data folder holds several builds or versions of the vendor software, name the one the question applies to (for example the current one). When you cannot tell which applies, return an empty list: the run then uses every file.
- `scope_note`: at most 500 characters: why these files, or why you could not tell which build applies. The gate refuses a scope entry that the manifest does not hold, and then uses every file.
- Copy no personal data, no byte dumps and no file content into the output.
- Return only `summary`, `subjects`, `hypotheses`, `scope` and `scope_note`.
