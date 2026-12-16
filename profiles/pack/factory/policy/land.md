# Land policy

This profile covers a repository that holds an Archon workflow pack. The land stage reads the default policy first and this file after it. The project runs with `land_gate: policy`: a maintainer's approving review is the decision to merge, and the factory merges what this policy allows.

A change lands without a question only when all of these hold:

- Its pull request has an approving review from a maintainer with write access to the repository, at its current head, and no review that requests changes.
- Every check the landing branch's rules require is green at its head.
- It touches no protected path. Protected paths: `.archon/**`, `.github/**`, `AGENTS.md`, `.archon/factory.json`, `.shared/**`, `.pack/**`, `archon-plugin.json`, `tools/ci.sh`, `rcf-land-queue/**`, `profiles/**`.

Otherwise the factory asks.

How it merges: through the forge, with a merge method the branch rules allow, as the automation identity. Never force, never rewrite history, never bypass the branch rules.

After it lands, the required checks are green on the landing branch. When they are not, the factory reports it and does not merge more changes into that branch.
