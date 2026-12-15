# Review policy

This profile covers a repository that holds a running service. A review lens reads the default policy first and this file after it.

- **Test checklist.** The review lists the steps a person takes to check the change by hand, and what each step must show. A change with no visible effect says so.
- **Rules.** Judge the change against `AGENTS.md` at the repository root.
- **Never write in the checkout under review.** Try a mutation in a scratch worktree. Name the worktree in every command that writes: keep its absolute path in a variable, start the command with a check that the path is a work tree of the repository, and never use a relative path for a write. A write in the checkout fails the whole review round.
- **OpenSpec.** In a repository with `openspec/` at its root, the rules are *OpenSpec rules* in `docs/profiles.md`, four folders above this file. The review applies what that section says for review.
