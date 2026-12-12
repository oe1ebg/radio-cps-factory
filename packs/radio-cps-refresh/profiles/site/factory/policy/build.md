# Build policy

This profile covers a repository that holds a website. The build reads the default policy first and this file after it.

- **Validation.** The repository's CI checks are the validation: build, tests and the browser tests. A change that alters what a visitor sees lists, in the pull request, the pages to open and what to look for.
- **Rules.** `AGENTS.md` at the repository root holds the project's rules. A change never breaks them.
- **Public repository.** No credentials, personal addresses, machine paths, usernames or private data in code, tests, docs, commits or the pull request.
- **Commits.** Conventional Commits, signed by the automation identity. The pull request body has one `Fixes #<n>` line per issue it resolves. Never force-push, never rewrite history.
