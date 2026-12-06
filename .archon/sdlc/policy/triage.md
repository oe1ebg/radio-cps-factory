# Triage policy

This repository's additions to the SDLC pack's default triage policy. Triage reads the default first and this file after it.

- **Scope.** The repository is one Archon workflow pack, the radio CPS factory. Read [`AGENTS.md`](../../../AGENTS.md), [`README.md`](../../../README.md) and [`docs/architecture.md`](../../../docs/architecture.md) before you route an item.
- **Wait for a maintainer** when an item would weaken a rule without saying so: a gate that passes more than before, the leak filter withholding less, device access, the automation identity or signing, publishing, or the trigger bindings. An item that names the exact rule change and its tests goes on.
- **No oracle content.** An item that quotes oracle content (captures, vendor tool names, radio memory data, how something was found) is blocked: the repository is public. Triage never repeats that content.
