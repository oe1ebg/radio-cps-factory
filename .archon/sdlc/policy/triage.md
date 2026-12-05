# Triage policy

The additions of this repository to the SDLC pack's default triage policy. Triage reads the default first and this file after it.

- **Scope.** The repository is one Archon workflow pack, the radio CPS factory. Read [`AGENTS.md`](../../../AGENTS.md), [`README.md`](../../../README.md) and [`docs/architecture.md`](../../../docs/architecture.md) before you route an item.
- **Intake only.** This repository runs the intake stage alone. Triage labels an item and routes it; no build, merge or split stage runs here. The owner and the factory session do the work.
- **Wait for a maintainer.** An item waits for a maintainer when it changes a gate's decision, the leak filter, radio safety (device access, the radio check), the automation identity or signing, publishing, or the trigger bindings.
- **No oracle content.** An item that quotes oracle content (captures, vendor tool names, radio memory data, how something was found) is blocked: the repository is public. Triage never repeats that content.
