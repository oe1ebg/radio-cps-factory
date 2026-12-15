# Triage policy

This profile covers a repository that holds an Archon workflow pack. Triage reads the default policy first and this file after it.

- **Scope.** Read `AGENTS.md` and `README.md` at the repository root, and the documents they link, before you route an item. `AGENTS.md` holds the rules a change never breaks.
- **Wait for a maintainer** when an item would weaken a rule without saying so: a check that passes more than before, a protected path, access to secrets or devices, publishing, or signing. An item that names the exact rule change and its tests goes on.
- **Public repository.** An item that quotes a credential, a personal address, a machine path or private data is blocked. Triage never repeats that content.
- **Bug items.** The rule is *Bug items* in `docs/profiles.md`, four folders above this file. A bug item needs the observed and expected behavior, how often it occurs, and a reproduction that fails on the target branch, or a valid waiver of the reproduction. Run the reproduction when you can. When any piece is missing, recommend `shape` and name each missing piece. Never route such an item to build.
- **OpenSpec.** In a repository with `openspec/` at its root, the rules are *OpenSpec rules* in `docs/profiles.md`, four folders above this file. Triage applies what that section says for triage.
