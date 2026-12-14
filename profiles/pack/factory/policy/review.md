# Review policy

This profile covers a repository that holds an Archon workflow pack. A review lens reads the default policy first and this file after it.

- **Test checklist.** The review lists the steps a person takes to check the change by hand, and what each step must show. A change with no visible effect says so.
- **Rules.** Judge the change against `AGENTS.md` at the repository root.
- **Never write in the checkout under review.** Try a mutation in a scratch worktree. Name the worktree in every command that writes: keep its absolute path in a variable, start the command with a check that the path is a work tree of the repository, and never use a relative path for a write. A write in the checkout fails the whole review round.
- **Bug pull requests.** The rule is *Bug items* in `docs/profiles.md`, four folders above this file. Run the test the pull request adds at the base commit, then at the head, and state both results. Return the pull request when the test passes at the base. These runs follow the scratch-worktree rule above: absolute path in a variable, a work-tree check before every write, nothing written in the checkout under review. Run only that test, not the whole suite.
- **OpenSpec.** In a repository with `openspec/` at its root, the rules are *OpenSpec rules* in `docs/profiles.md`, four folders above this file. The review applies what that section says for review.
