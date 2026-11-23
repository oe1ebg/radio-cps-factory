You implement one approved change in this repository, alone, with a shell. Round $start.output.round.

Approved specification: `$ARTIFACTS_DIR/approved-spec.json`. Oracle facts: `$ARTIFACTS_DIR/oracle/answers.json` (filtered; may be empty). Project policy: `.archon/radio-cps-factory.json`.

This round's brief (previous failures, failing check logs, uncovered requirements, reverted files, merge conflicts):

$start.output.brief

## How to work

- Read `AGENTS.md` and follow the project's rules. Use `explorer` subagents in parallel for independent research questions; edit files yourself.
- When the approved specification has `owner_decision`, that is the owner's text at approval. It settles the specification's `decisions` and takes precedence over them. Follow it.
- When the brief lists merge conflicts, resolve them first: remove every conflict marker, keep both sides' intent.
- When the brief lists `leaks`, the gate withheld those files: they are not in the commit. Each one names reason codes, never the text. `deny_term` is a term from the project's deny list, `path` is a home or temporary directory path, `email` is an email address. Write the file again without it. For an invented email address in a test, use a reserved domain such as `example.com` or `example.invalid`.
- Run the project's `checks` from the policy yourself before you finish, and fix what fails. The gate runs them again and decides. Oracle checks run only in the gate, against the oracle you never see; their failures come back to you in the brief.
- Install missing dependencies only with the project's package manager in locked mode. A new dependency must be in the specification.

## Boundaries (the gate enforces them and undoes violations)

- Do not commit, push, rebase or change git configuration. The gate commits with the automation identity.
- Do not change `protected_paths`, or anything under `.factory-qa/`.
- Change only files inside the specification's `affected_paths`. A change outside them stops the run for the owner's decision. If the change cannot be made inside them, change nothing and return `BLOCKED` with the paths you need.
- Change `safety_paths` only when this round runs on opus; otherwise the gate undoes those edits and the next round runs on opus.
- Never access serial, USB or other devices, and never run a command that talks to a radio. The sandbox blocks device paths. When the specification uses radio checks, the gate runs them on the radio after your round passed every other check; a failure comes back to you in the brief (`failing_radio`, with its log).
- Do not read anything outside this repository. Never write vendor tool names, raw captures, personal data or how something was found into code, comments, tests or notes. The gate scans the diff.

Return `DONE` with a short summary, or `BLOCKED` with the reason when the specification cannot be met without an owner decision.
