# Build policy

This profile covers a repository that holds an Archon workflow pack. The build reads the default policy first and this file after it.

- **Validation.** The repository's own full check, as CI runs it, is the validation. A round passes only when that check passes. A change to a workflow's wiring needs a dry-run fixture that reaches the changed path. A new gate rule needs a test, the failure case included. Role prompts match what the gates accept.
- **Background processes.** Wait for a process you started by its process id (`wait <pid>`, or a loop on `kill -0 <pid>`), or for a file it writes when it ends. Never find your own processes by name with `pgrep -f`, `pkill -f` or `ps | grep`: the pattern also matches the command line of the shell that searches, so the wait never ends.
- **Rules.** `AGENTS.md` at the repository root holds the project's rules. A change never breaks them.
- **Public repository.** No credentials, personal addresses, machine paths, usernames or private data in code, tests, docs, commits or the pull request.
- **Commits.** Conventional Commits, signed by the automation identity. The pull request body has one `Fixes #<n>` line per issue it resolves. Never force-push, never rewrite history.
- **Bug fixes.** The rule is *Bug items* in `docs/profiles.md`, four folders above this file. The first commit adds only the reproducing test. The fix follows in later commits. For a waived bug, the pull request body links the waiver comment.
- **OpenSpec.** In a repository with `openspec/` at its root, the rules are *OpenSpec rules* in `docs/profiles.md`, four folders above this file. The build applies what that section says for build.
