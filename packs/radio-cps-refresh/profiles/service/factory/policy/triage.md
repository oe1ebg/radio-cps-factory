# Triage policy

This profile covers a repository that holds a running service. Triage reads the default policy first and this file after it.

- **Scope.** Read `AGENTS.md` and `README.md` at the repository root before you route an item.
- **Wait for a maintainer** when an item would weaken a rule without saying so: a check that passes more than before, a protected path, access to secrets or devices, publishing, or signing. An item that names the exact rule change and its tests goes on.
- **Public repository.** An item that quotes a credential, a personal address, a machine path or private data is blocked. Triage never repeats that content.
- **OpenSpec.** In a repository with `openspec/` at its root, the rules are *OpenSpec rules* in `docs/profiles.md`, four folders above this file. Triage applies what that section says for triage.
