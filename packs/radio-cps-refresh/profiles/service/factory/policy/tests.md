# Test policy

This profile covers a repository that holds a running service. The tests stage reads the default policy first and this file after it.

- **Which checks.** The checks the branch rules require are the ones that count. Do not add, skip or weaken a check to get a green result.
- **New behavior.** A change that adds or alters behavior adds a test that fails without the change. A change without a test says why none is needed.
- **Failures.** A failing check is reported with its output. A flaky check is reported as flaky, not rerun until it passes.
- **OpenSpec.** In a repository with `openspec/` at its root, the rules are *OpenSpec rules* in `docs/profiles.md`, four folders above this file. The tests stage applies what that section says for tests.
