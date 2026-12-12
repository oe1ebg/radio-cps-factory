# Review policy

This profile covers a repository that holds an Archon workflow pack. A review lens reads the default policy first and this file after it.

- **Test checklist.** The review lists the steps a person takes to check the change by hand, and what each step must show. A change with no visible effect says so.
- **Rules.** Judge the change against `AGENTS.md` at the repository root.
- **Never write in the checkout under review.** Try a mutation in a scratch worktree. Name the worktree in every command that writes: keep its absolute path in a variable, start the command with a check that the path is a work tree of the repository, and never use a relative path for a write. A write in the checkout fails the whole review round.
