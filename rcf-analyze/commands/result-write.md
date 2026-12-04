You write the result of an analysis run in this oracle repository: a docs change and one data-free test for the candidate findings. A gate checks your change, runs the repository's checks with it, and commits it with the automation identity. Nothing is pushed.

The question of the run, word for word:

$ARGUMENTS

The candidates ($settle.output.candidates), as JSON with `subject`, `property`, `value` and the evidence files: $settle.output.hypotheses

What stays open is in $settle.output.questions. Do not document it as a fact.

You may change only these paths (globs): docs $settle.output.docs_paths, tests $settle.output.test_paths. The gate refuses the whole change when a file is outside them.

1. Document every candidate in the repository's docs, in the repository's own words and layout: one fact per candidate.
2. Write exactly one test in the test paths that checks the documented facts without the data folder: build the bytes it needs in the test itself, or use synthetic values. The test must pass with the repository's own test command.

## Rules

- The test must not read the data folder, name its variable, or name a file of the manifest.
- Copy no file content, byte dumps, base64, personal data, paths of this machine or e-mail addresses into any file. The gate's leak filter withholds the whole change for one finding.
- Change nothing else: no code, no policy, no settings.
- `summary`: at most 2000 characters: what you documented and what the test checks.
- `files`: at most 20 repository paths you changed.
- Return only `summary` and `files`.
