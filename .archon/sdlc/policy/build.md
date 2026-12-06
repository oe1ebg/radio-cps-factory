# Build queue policy

This repository's additions to the SDLC pack's default build policy. The queue reads the default first and this file after it.

- **Validation.** `tools/ci.sh` is the full validation, as CI runs it: unit tests, workflow validation and every dry-run fixture. A round passes only when it ends with `== all checks passed`.
- **Rules a change never breaks.** [`AGENTS.md`](../../../AGENTS.md) holds them. Gates decide, agents propose; fail closed. A test for every new gate rule, including the failure case. A wiring change needs a dry-run fixture that reaches the changed path. Role prompts match what the gates accept.
- **Public repository.** No target project names, absolute paths, usernames, e-mail addresses, credentials, run IDs, machine settings or oracle content in code, tests, docs, commits or the pull request.
- **Commits.** Conventional Commits, signed by the automation identity. The pull request body has one `Fixes #<n>` line per issue it resolves. Never force-push a branch a maintainer has reviewed.
- **Done is a pull request.** The queue never merges: merging is the owner's step.
