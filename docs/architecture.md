# Architecture

`radio-cps-factory` is an Archon 0.17 workflow pack for one kind of project: radio programming software (CPS) built from a reverse-engineering oracle. It delivers one change per run as a signed branch and a PR. It never merges and never force-pushes. Agents never access a device; the physical radio is used only in a radio session planned with the operator, after the candidate was validated against the project and the oracle.

It replaces the earlier generic Factory pack for these projects. That pack stays in its own repository until a side-by-side comparison on real orders is done.

Archon's Console draws the pack from the `display:` words in each workflow: the phases and cards of a run, and a label and a line per node. The engine never reads them.

The nodes that must not change the checkout declare `mutates_checkout: false`. These are the read-only agents `oracle-questions` and `specification`, and the gate nodes `questions`, `answers`, `spec-decide`, `spec-check`, `spec-result`, `verdict`, `result` and `radio-plan`. Archon compares the checkout's git-visible state before and after each of these nodes, and fails the node, naming the changed paths. Writes to the run's artifacts and inside `.git` (`git fetch`, `git merge-tree`) do not count.

## What a run does

`rcf-deliver` takes one request:

1. **Preflight.** Archon 0.17.x, git 2.38 or newer, the project policy as it is now on `target_branch` (fetched from `target_remote`, not the run checkout's copy: an adopted old branch must not bring older rules; a difference is recorded and shown in the specification review), the automation signing identity (a test signature made with its key must verify against its allowed signers), the deny lists, device isolation, `gh` when the policy publishes PRs, the oracle path, at least `min_free_gb` of free disk and at most `max_worktrees` worktrees. The policy check refuses an unknown key, a value of the wrong type and a `requirement_pattern` with capture groups. Any problem fails the run before an agent starts; see Failed node.
2. **Init.** Records the policy and the oracle fixture digests, and stacks on the open `rcf-deliver` PR stack (policy `stack`). A run whose branch already has an open PR (for example `--adopt` of an earlier run, to merge the target into its PR) does not stack: it keeps its checkout and builds against that PR's base. It finds the pack's PRs by the run line of their body, not by branch names, which differ between Archon 0.14 and later versions. When several independent stacks are open, it stops before agents start and names their last PRs; run again with `target_ref`. With the inputs `seed` and `seed_paths`, it copies the named files of an allowed seed project at one commit into the run's artifacts (`seed/`, `seed.json`). Every round checks the copy against its digest in the run state and copies it again if it changed. `finish` removes the copy. A run stopped at the specification is cancelled and skips `finish`; the gate removes the copy there before the run ends. Any other cancelled run skips `finish` and keeps the copy in its run artifacts.
3. **Oracle desk** (only with `oracle.enabled`). An agent lists the protocol facts the change needs. The `rcf-oracle` child workflow answers them from the oracle, and only filtered answers come back (see below).
4. **Specification** (opus). Requirements `REQ-n`, each traced to the project's spec IDs or marked `new`, with acceptance criteria and a verification method: `test`, `oracle` or `check:<id>`. The gate stops the run on open questions, unknown spec IDs, a protected path or missing safety requirements. It runs the outbound leak filter of publish on the text that publish sends: the title, the commit message, the summary, and each requirement's ID, spec IDs and verification method. A finding is a gate problem with the field and its reason codes, so the specification is reworked before any round runs. The owner is asked only when the specification has decisions, new dependencies or safety paths, or when the order is large (more than `approve_over_requirements` requirements or `approve_over_affected_paths` affected paths). The owner's text at approval becomes `owner_decision` in the approved specification, inside its digest, and the implementer and QA follow it. The leak filter checks that text first.
   - **Rework**: the specification runs in a loop. Gate problems alone go back to the specification agent without the owner. When the specification has questions, the owner answers in the approval text and the specification is reworked with the answers. When it needs approval, the owner approves, rejects with text to get a reworked specification, or rejects without text to stop. At most 3 reworks; after that a stop goes to the owner and ends the run. Each reworked specification is checked again and gets its own digest and approval. The owner's answers and feedback reach only the specification agent on this machine, without a leak scan; what leaves the machine is filtered at publish. When the leak filter withholds an approval text, one more specification round returns the same specification so the owner is asked again.
5. **Rounds** (at most `max_rounds` implementation rounds, plus at most `max_qa_retries` QA-only retries and two sync rounds):
   - The gate merges the latest target into the candidate (a signed merge commit, never a rebase). Conflicts go to the implementer. While conflict markers remain, the checkpoint commits nothing and keeps the merge open, so the next round can resolve it.
   - **The implementer** works with a sandboxed shell and can start parallel read-only `explorer` subagents. It runs on sonnet and leaves `safety_paths` alone. When the specification touches safety paths, a second implementer on opus follows in the same round and changes only safety-path files; the handoff gate first undoes sonnet's edits there, and the checkpoint restores every other file opus changed to sonnet's version. Undone edits go back to the round's base: with an open merge, that is the merge result, so the target's changes and conflicts stay.
   - **Checkpoint gate.** First removes what the agents' sandbox leaves where they ran commands: each untracked `.claude` folder that holds only empty `.cc-writes` folders. git never commits them, but the project's checks would see them. The QA gate does the same before it runs QA's tests. Then it reverts edits to protected paths and `.factory-qa/`, back to the round base: with an open merge, that is the merge result, so the target's changes to those files stay. A restore removes what is at the path and writes a new regular file with the base content and mode; it never writes through a symbolic link. When a directory in the path is a symbolic link, or a directory is at the path, the gate refuses and the node fails. In an order without safety paths, a safety-path edit is out of scope like any other, and the verdict stops the run. Runs the policy's `generate` commands, outside the agents' sandbox and without device access, for files the agents cannot produce there (a lockfile, for example). A command runs when the round changed a file in its `when_changed` globs. It keeps only its `outputs`: any other file it changed is put back, and a failed command keeps nothing and fails the round like a check. Scans every changed file under its real name, as git lists it: each added line, the name of a new file, and the whole content of a binary file. Discards a file with a finding, and an entry it cannot read (reason code `unscannable`); a discarded file is never committed. Commits with the automation identity. Runs `checks` and `oracle_checks` without device access. Verifies that the oracle fixtures are unchanged.
   - **Independent QA** writes tests under `.factory-qa/` from the specification. The gate runs them at the exact commit, computes coverage for every requirement, then deletes them. The next round's brief names each failing QA test with its requirements and the end of its output (`qa_failures`, at most six), never QA's files. A requirement without a test is QA's gap: QA runs again on the same commit, without a new implementation, and tests that already passed at that commit still count. The same holds for a refused QA test, unless a valid QA test failed or QA reported a defect: then the implementer repairs first, and QA fixes its tests in the next round. A QA change outside `.factory-qa/` always makes QA run again, because its tests ran on a changed tree. On a new commit, for example after a repair round, the gate runs the earlier passing QA tests again from their saved files, and they count when they pass at that commit. QA writes tests for every other requirement; a test whose file QA writes again, or whose id it reuses, replaces the earlier one. An earlier test that QA lists again unchanged (same id, argv and cwd) without writing its files is no replacement: it still counts. The `qa_setup` commands are binding: when one fails, or has no record of a pass at the commit, QA fails. The round is not ready, and the next round's brief names the command and its log as a defect. The `timeout_seconds` of QA tests (default 300, at most 1800 each) must add up to at most 6900 seconds, with the earlier tests that run again at a new commit; the gate refuses a longer list as a QA defect before any test runs. A QA test may name `cwd`, a folder inside the checkout to run in (for a package with its own test configuration). The gate then reads its `.factory-qa` paths from that folder, and every one must still lead into `.factory-qa/`. A test may name a folder inside `.factory-qa/` that holds a file QA wrote instead of a file (`pytest .factory-qa/py`), or run in such a folder without naming a file (`cargo test` in QA's own crate): the tool finds only QA's files there. A re-run on a new commit restores that folder.
   - **Verdict**: ready, repair, or stop (blocked, no progress or round limit). No progress means: the same commit, the same failing checks and the same QA coverage as the previous round, and the checkpoint withheld or reverted nothing that the previous round did not already lose. A file that the leak filter withholds for the first time gets another round, so the implementer sees its reason codes.
   - **Scope**: a round is ready only when the run's own commits stay inside the approved `affected_paths`. A merge commit of the run counts too: the checkpoint commits the work of a round that merges the target inside the merge commit. The gate merges the two parents again and counts every file in which the merge commit differs from that plain merge, and every file that the plain merge leaves in conflict. Files that only the target changed do not count. This needs git 2.38 or newer; when the plain merge cannot be computed, the verdict fails. When a round changed other files and passed everything else, the run waits for the owner (`path-review`, as for a blocked implementer). If the owner approves, the gate adds the paths to the approved specification (`path_approvals`, with a new digest in the run state), and the next round validates the same work again without the implementer. If the owner rejects or doesn't answer, the run stops. Paths in `protected_paths`, safety paths of an order without them, and a third request in one run are never asked: those runs stop, and the owner continues with a new run from the branch. An approved round does not count against `max_rounds`. A round that is not ready also computes the out-of-scope files, without failing on them or asking the owner. The next round's brief lists them in `outside_scope`: the implementer reverts them, or returns `BLOCKED` with them in `needed_paths`. A blocked request includes every such file that the owner may approve, so the owner decides about all extra paths at once.
   - **Unchanged candidate**: a round is ready only when the candidate has a commit that its base does not have; merge commits do not count. Otherwise the run stops, and `publish` refuses before any push.
   - **Signatures**: a round is ready only when every commit the run made carries a good signature of the automation key. The run's commits are those after the commit the run started from that are not part of the target; its merge commits count. Commits of the target, of a stack parent and of a carried branch are not judged. A commit without that signature stops the run, and `publish` refuses before any push.
   - **Rejected commit**: when a commit hook of the project rejects the gate's commit, the checkpoint records the hook's output and runs no check. The output goes through the leak filter and is cut to 2000 characters. The work stays in the checkout, uncommitted, and the next round's brief carries the message (`commit_rejected`). The same rejection twice in a row stops the run. A target that advanced is merged after the work is committed.
   - **Blocked implementer**: when the implementer returns `BLOCKED` and changes nothing, or needs paths outside `affected_paths`, the gate skips the checks and QA and the owner is asked in the same round (`path-review`). The review shows the implementer's reason and notes, and the files it needs outside `affected_paths` (`needed_paths`), if any; both are one question. Work the implementer did before it stopped is committed; the checks do not run when the implementer needs paths, because they cannot pass without them. The owner approves with text, approves without text, or rejects. Approval adds the needed paths to `affected_paths`. Approval text goes through the leak filter and the length limit of the specification approval (`OWNER_TEXT_MAX`); it is never cut. A text that fails either is refused and the owner is asked again (at most three refusals per run). The next round implements, and its brief carries the text as `owner_answer`. The prompts tell the implementer to make every change it can inside `affected_paths` before it asks for paths, and that `owner_answer` answers the question without making the task smaller. Approval without text is a plain retry. A rejection or no answer stops the run. A question without needed paths is asked at most twice per run (`BLOCKED_QUESTIONS`); after that, and for needed paths that cannot be approved (protected paths, safety paths of an order without them, a third path request), a blocked round goes to a second round as before, and a second blocked round in a row stops the run. An answered round does not count against `max_rounds`.
   - **Stack parent gone**: when the branch the run builds on (the stack parent, or a published `target_ref`) is no longer on the remote, the gate checks whether its commits are in the target branch. If they are, its PR was merged and the run continues on the target branch. If they are not, the gate stops at round start, verdict or publish, before any push, and names the branch: restore the branch on the remote and resume the run, or start a new run with `target_ref` set to this run's branch.
   - **Stack parent merged and kept**: a repository may keep a branch after its PR is merged. When the tip of the branch the run builds on is in the target branch, the gate treats it as merged: the run continues on the target branch and the PR goes there. Like the deleted case, this relies on merge commits; a squash-merged parent is not seen as merged.
   - **Sync round**: when a round passes but the target advanced meanwhile (for example the stacked parent PR was merged), the candidate is not ready yet. The next round merges the target and runs the checks and QA again at the merge commit. The implementer works only on merge conflicts. After two sync rounds the run stops.
6. **Radio session** (only when a requirement verifies with `radio:<id>`): the run pauses and asks the operator to connect and prepare the radio, with the steps for each radio check. On approval, the gate runs the policy's fixed radio checks with only the radio's port open. See [Physical radio](#physical-radio).
7. **Finish** (runs after success and failure) removes QA scratch.
   - **Failed node**: when a node fails (preflight, an agent error, a gate error), `finish` still removes the scratch, then `finish` and `result` fail with the failed node and its error. The run ends failed; no escalation waits for the owner. Fix the cause and `archon workflow resume <run>` runs the failed node again, then `finish` and `result`; or `archon workflow abandon <run>`. The escalation is only for rounds that ended with a verdict that is not ready.
   - **Provider limit**: when only the agent provider's usage or rate limit failed, Archon resumes the run itself when the limit resets (`workflows.autoResumeOnQuotaReset`, on by default). The loop starts the round again under its own number; a round without a verdict uses no round budget and is counted once (also as a sync round, a QA retry or an approved-paths round). Edits that the failed attempt left in the checkout are not the round's base: the round keeps the base of its first start, so the gates still undo those edits on protected paths, `.factory-qa/` and safety paths. When the failed attempt got past the handoff, the gate first puts the files outside safety paths back to the handoff version. If Archon does not resume it, `archon workflow resume <run>` does.
8. **Publish**: leak filter on the PR title, body and commit messages, then a push without force and a draft PR. The PR leaves draft only when the operator can merge it: when its base is `target_branch`. A PR to a stack parent's branch stays a draft, and its body says to mark it ready after that branch is merged. When `gh` cannot mark the PR ready, it stays a draft and `publication.json` records the error. When the run's branch already has an open PR to the same base (a run that brings that PR up to date), the push updates it, the PR text becomes a comment on it and the PR gets the same draft state; an open PR to another base stops before the push. Otherwise the owner gets an escalation with the reason and the evidence path.

## Why one implementer

The earlier Factory pack split each order into up to three parallel workers in separate worktrees, then merged their patches. That cost file ownership rules, plan interfaces, an integration-repair agent, an integration lock and trial merges. About a third of its fixes were in that machinery. The design assumes small orders, and their parts share files: spec notes, dictionaries, fixtures. The split saved little and failed often.

v2 has one implementer per run. Parallelism is still available in two places:

- **Inside a run**: the implementer starts several `explorer` subagents in the same checkout. Nothing has to be merged.
- **Across runs**: different projects run at the same time. Keep one run per repository, and about three runs per machine: heavy parallel builds made timing-sensitive tests fail.

## Oracle desk and confidentiality

Confidential knowledge from an oracle must never reach a project repository. Confidential means:

- names of vendor tools,
- raw captures and data dumps,
- personal data from radio memories (callsigns, names, channel names, IDs),
- how something was found.

Archon may keep its local records of oracle runs. They stay on the machine.

How the pack keeps it out:

| Layer | Mechanism |
| --- | --- |
| Separate run | `rcf-oracle` is a child workflow with its own run record and artifacts. Its `returns:` node is the filter, so the parent receives only the filter's output. |
| Narrow agent | Read, Grep and Glob only. No shell, no network, no user settings. |
| Typed answers | Facts with a fixed property list and length limits, fixture IDs from the exported manifest, a note of at most 200 characters. No free text beyond that. |
| Deterministic filter | `leakguard.py` checks every string against the deny lists and detectors for byte dumps, hex and base64 runs, paths, data file names, emails, callsigns, numbers of seven or more digits, MAC addresses and method words (capture, sniff, trace, decompile, …). A hex run counts from 48 digits, so a git commit SHA passes; a base64 run needs both an uppercase and a lowercase letter, so a lowercase repository path passes. One hit withholds the whole answer. It never redacts, and its findings carry reason codes only. For a file the checkpoint withholds, the finding also names the line numbers, and the gate keeps the implementer's version in the round's artifacts (`rounds/<n>/withheld/`), which stay on the machine and are never committed. The implementer changes only those lines. |
| Second filter | The parent filters the child's result again before it uses it. |
| Outbound | Every round's changed files are scanned under their real names: the added lines for deny terms, home paths and emails, the names of new files for deny terms, and the whole content of a binary file (a file with a NUL byte) for deny terms and home paths. A file that fails is restored and never committed. The PR title, body and commit messages get a wider scan: deny terms, byte dumps, hex and base64 runs, paths, data file names, emails and callsigns. It leaves out the detectors for long numbers, MAC addresses and method words on purpose. One hit stops publication and nothing is pushed. |

Limit: the Claude sandbox restricts the shell, not the Read tool. A delivery agent could read an oracle directory by absolute path if it knew it. The prompts never name the path, and the outbound filter blocks deny-listed content in anything that would leave the machine. Keep vendor tool names and other identifying terms in the deny list.

## Several oracles

A shared kit must stay correct for every radio family that uses it, so its policy lists one oracle per family under `oracles`:

```json
"oracles": [
  {"id": "family-a", "source_env": "KIT_ORACLE_A", "fixtures": ["conformance/oracle/family-a/**"],
   "checks": [{"id": "conformance-a", "argv": ["..."]}]},
  {"id": "family-b", "source_env": "KIT_ORACLE_B", "fixtures": ["conformance/oracle/family-b/**"],
   "checks": [{"id": "conformance-b", "argv": ["..."]}], "deny_list_env": ["KIT_DENY_B"]}
]
```

- The question agent tags each question with its oracle. One `rcf-oracle` child runs per oracle with questions, in parallel, and sees only that oracle and its own questions.
- Every deny list applies everywhere: one family's terms are blocked in the other family's answers, in diffs and in PR text.
- The parent accepts an answer only from the child of the oracle that was asked. A failed child leaves its questions unanswered.
- Every round runs every oracle's checks. Shared code that breaks one family never becomes ready.
- A requirement verifies with `oracle` (all oracles' checks) or `oracle:<id>` (one oracle's checks).
- Each oracle's fixtures must be protected paths; their digests are checked together.
- An oracle without `source_env` has fixtures and checks but no oracle desk.

The single-oracle form (`oracle`, `oracle_checks`, `oracle_fixtures`) is the same as one oracle with the id `default`.

## Physical radio

The hard reverse-engineering work happens in the oracle repositories. The factory uses the real radio only to confirm a change that already passed everything else, and only with the operator at the bench.

- **Agents never touch a device.** The implementer and QA run in a sandbox that denies every serial and USB device. No agent can send a command to the radio. The sandbox lets them listen on localhost, for test servers such as a browser test runner. Outbound traffic stays limited to the listed package and source domains.
- **Fixed commands only.** The radio checks are argv commands in the project policy (for example a read into a local file), and the policy file protects them only when the project lists it in `protected_paths`. List it there. A running order always uses the policy frozen at its start, so a change to the file takes effect only after the owner merges it.
- **Planned at the specification.** A requirement verifies with `radio:<check id>` only when the real radio is needed. Every such specification needs the owner's approval; the review shows the setup, each check in order, whether it writes, and the operator's steps.
- **Validated first.** The rounds must have passed every project check, every oracle check (a radio policy requires oracle checks), unchanged oracle fixtures and independent QA at the exact commit. The gate checks this again before any radio command runs.
- **Operator session.** After the rounds the run pauses with an attention item: the candidate, the setup and the steps. The operator approves when the radio is connected and they are present; the run can wait as long as needed. Rejecting ends the radio stage without touching the radio.
- **One port.** Each radio command runs under a sandbox that opens only the radio's port (from the machine variable named by `port_env`: `/dev/cu.*` or `/dev/tty.*` on macOS, both names opened; `/dev/ttyUSB*`, `/dev/ttyACM*` or `/dev/serial/by-id/*` on Linux, the link and its device opened); every other device stays denied. One run at a time per radio, machine-wide; the lock follows the physical port, whatever name points to it.
- **Checked before the operator is asked.** The specification gate checks that the port variable of each radio the order verifies with (`radio:<check>`) holds a serial device path. A missing one stops the run before any code is written and goes to the owner. An order without a radio check runs without any port variable. Before the session, `radio-plan` checks it again and checks that the target has not advanced since the last round; otherwise the operator is not asked and the run escalates (continue with a new run from its branch).
- **A transfer is never cut off.** Each radio command runs in its own session and holds the radio's lock with the gate. When the run is cancelled during a transfer, the running check finishes first, with the lock held; then the run stops as cancelled and runs no further check. The locks are taken before the session is recorded, so a session that could not get its lock can be tried again.
- **One session per run.** The checks run in order and stop at the first failure. A failure escalates to the owner with its log; a fix is a new run from the run's branch, with its own session.
- **Several radios.** A project with more than one radio lists them under `radios`, each with its own port variable, setup and checks. One session covers every radio the order needs: the operator sees each radio's setup and steps, and each radio's checks run with only that radio's port open, under that radio's own lock. A missing radio blocks the session before any check runs.
- **Radio data stays local.** Outputs go to the run's local artifacts (`{out}`); the PR shows only pass or fail.

```json
"radio": {
  "port_env": "PROJECT_RADIO_PORT",
  "setup": "Connect the radio by USB, power it on, leave the menu closed.",
  "lock_wait_seconds": 1800,
  "checks": [
    {"id": "radio-read", "argv": ["tool", "read", "--port", "{port}", "-o", "{out}/image.bin"],
     "timeout_seconds": 900, "writes": false, "operator": "Start the transfer on the radio when the tool waits."}
  ]
}
```

## Devices

- **Gate commands** (checks, oracle checks, QA tests, `qa_setup`) run without device access. Each runs in its own session. When Archon ends a gate (cancel, abandon, node timeout), the gate first ends the running command and its process group. A radio command is the exception: it keeps running. On macOS, `sandbox-exec` with a profile that denies `/dev/cu.*`, `/dev/tty.*`, `/dev/usb*`, `/dev/hid*` and `/dev/bpf*`. On Linux, bubblewrap mounts the host filesystem without device nodes and gives the command an empty `/dev` (`null`, `zero`, `random`, `tty`, `pts`, `shm`), so no serial, USB or HID device exists for it. Where neither works (another platform, no `bwrap`, user namespaces disabled), preflight refuses to run, because the sandbox also hides the secrets of the factory (see the next item). `allow_device_access: true` turns off only the device denial, and only where a sandbox exists.
- **Secrets of the factory.** Commands that the implementer wrote or influences (checks, oracle checks, `generate` commands, QA tests, `qa_setup`, the project's commit hooks during the gate's commit, radio checks) run without these environment variables: `FACTORY_SIGNING_CONFIG`, every deny-list variable, every oracle source variable, every radio port variable (a radio check keeps its own), and the credentials `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`, `GITHUB_ENTERPRISE_TOKEN`, `SSH_AUTH_SOCK` and `ANTHROPIC_API_KEY`. `PATH`, `HOME`, `LANG` and the rest stay, because builds need them. The same sandbox also denies them read access to the folder of the automation private key (only the key file when that folder is the home directory or `/`), the identity file, and each file that a deny-list variable names. Network access stays as it is. This applies also with `allow_device_access: true`: the sandbox then denies only these reads, and preflight stops where no sandbox exists (macOS `sandbox-exec`, Linux `bwrap`). The gate's own git commands keep the full environment. They need the key. The gate's commit therefore has two steps: git commits without a signature, and the project's hooks run in that step under the sandbox. Then the gate signs the commit in place (`commit --amend`, no hooks). A failed signature resets the commit. The hooks of the gate's commit get `RCF_DIFF_FILTERED=1`: the leak filter has already checked every change the implementer made against the deny lists, and the rest of the commit is content of the target branch. A project hook that checks a deny list and finds it empty skips that check when this variable is set, and fails as before when it is not.
- **Agent shells** run in the Claude sandbox with the same device paths denied, and network access limited to package registries and GitHub. Some project tools cannot work there: pnpm, for example, locks a folder in `/tmp` named after the user ID, and the sandbox accepts only that exact path, which the pack cannot name. The implementers therefore have a `run_check` tool (an Archon node tool, `mcp__archon__run_check`). It runs one of the policy's `checks` by id on the checkout as it is, through the gate: without device access and without the factory's secrets, like the checkpoint's checks. It runs no oracle check, `generate` command or radio command. Each call writes its log to `rounds/<n>/agent-checks/`. The result only informs the implementer; the checkpoint runs every check again and decides. Node tools need Archon 0.15 or newer. A live probe confirmed that `cat` and Python `open` on `/dev/cu.*` fail with "Operation not permitted". On Linux the Claude sandbox always gives agents an empty `/dev`. Tool caches are writable at their macOS and Linux locations; a cache folder that does not exist when the run starts is not writable on Linux, so create it once outside the run (for example by one local build).

## No leftover worktrees

- v2 creates no worktrees of its own. QA works in the run's checkout under `.factory-qa/`, and the gate deletes that directory after each QA run and again in `finish`.
- One implementer means no child worktrees. The run's worktree becomes the PR branch. After the merge, `archon isolation cleanup --merged` (or the bundled `archon-worktree-cleanup`) removes it.
- A cancelled run skips `finish`. Abandon it with `archon workflow abandon <run>`, which removes its worktree and keeps its branch.
- Preflight refuses to start above `max_worktrees` or below `min_free_gb`.
- `tools/rcf_sweep.py <project>` lists the worktrees that Archon created for runs that are no longer live. A failed run counts as live, because `archon workflow resume` can continue it. With `--apply` it saves unpushed commits in a bundle, changes in a binary-safe diff, and untracked and ignored files in archives (it never overwrites an earlier salvage file), then removes those worktrees. It keeps every worktree that Archon does not list or that is outside Archon's workspaces directory, so a worktree you made by hand stays. `--apply` refuses when Archon cannot report its worktrees or its live runs. The tool acts on that one project only. `archon isolation cleanup` and `archon complete` act on every registered project.
- The pack keeps two things on purpose. A run's local branch stays, so a later run can continue from it; `archon complete <branch>` removes the worktree and the local branch and keeps the remote branch. No code deletes the `rcf/orders/*` state documents; remove one with `archon state delete <name>`.

## Install

The repository root is the plugin root: `archon-plugin.json` declares the entrypoints `deliver` (`rcf-deliver/`) and `oracle` (`rcf-oracle/`); folders without a workflow YAML (`tests/`, `docs/`, `tools/`) are not loaded.

| Use | Install | Run |
| --- | --- | --- |
| Published release | `archon plugin add oe1ebg/radio-cps-factory@v1.0.0` (public repository only) | `archon workflow run oe1ebg/radio-cps-factory:deliver "…"` |
| Development, or a private repository | `python3 tools/rcf_release.py --dev`, or `python3 tools/rcf_release.py v1.0.0` for a signed tag | `archon workflow run rcf-deliver "…"` |

Use one of the two on a machine, not both. A run freezes the pack it starts with, so an install or update affects only new runs. The pack does not include Archon's bundled workflows, so it works installed as well as linked.

Machine settings go in `~/.archon/.env`: `FACTORY_SIGNING_CONFIG` (the automation identity, see [Install](../README.md#install)), each deny list variable the policies name, and each oracle source variable. For a repository reference, the oracle desk keeps one clone per oracle under `~/.archon/radio-cps-factory/oracles/`, fetches it before each run and checks out the reference detached. That clone is outside every project repository and is reused, so it leaves nothing behind. Set them there, not only in your shell: after an approval the run continues in the Archon server, which does not see your shell's variables. Neither the oracle path nor its repository reference appears in a project repository.

## Project policy: `.archon/radio-cps-factory.json`

Preflight refuses a key that is not in this table, and a value of the wrong type (`"false"` is not `false`).

Path globs work as in gitignore: `*`, `?` and `[...]` stay within one path segment; `**` as a whole segment matches any number of segments (`dir/**` is the whole tree, `**/x` is `x` at any depth). The specification check reports a glob in `affected_paths` only when some path can match both it and a protected or safety glob, and its stop message names each pair.

| Key | Meaning |
| --- | --- |
| `schema_version` | `1` |
| `checks` | `[{id, argv, timeout_seconds}]`, run at every round. Required. `timeout_seconds` is 1–7200, default 300. The timeouts of `checks` and of all oracle checks together may be at most 6900 seconds: one gate node runs them, and Archon ends that node after 7200 seconds. |
| `oracle_checks` | Checks that compare the product with the oracle. A check may name `{oracle}` in its argv: the gate replaces it with the path of the oracle's pinned clone, so the check can run the oracle's own decoder on the project's synthetic files. Records keep the placeholder and mask the path. Requirements with `verification: oracle` need them. |
| `oracle_fixtures` | Globs of the exported fixtures. They must also be in `protected_paths`. Their digests must not change during a run. |
| `protected_paths` | Globs only the owner may change. Agents' edits there are reverted. Nothing is protected by default: list the policy file here to protect it (a running order uses the policy frozen at its start, so a change takes effect for runs started after the owner merges it). `dir/*` is refused here and in `safety_paths`: write `dir/**` for the whole tree, or name the files. |
| `safety_paths` | Radio-safety code: write paths, session machine, refusal tests. Only opus edits them, and only that part of an order runs on opus, and the owner approves such a specification (`approve_safety_changes`, default `true`). |
| `safety_requirements` | Spec IDs every safety change must cite, for example the backup-before-write rule. |
| `approve_safety_changes` | Default `true`: the owner approves every specification that touches `safety_paths`. |
| `qa_allowed_executables` | The only `argv[0]` values QA tests may use. No shells. |
| `generate` | Commands the gate runs before the commit, for files the agents cannot produce in their sandbox: `[{id, argv, timeout_seconds, outputs, when_changed}]`. `outputs` lists the files or globs a command may write (required); `when_changed` lists the inputs that make it run (empty: every round that changed files). For example, `pnpm install --lockfile-only` with outputs `["pnpm-lock.yaml"]` and when_changed `["**/package.json", "pnpm-workspace.yaml"]`. Their timeouts count with the checks. The outputs must be inside the order's `affected_paths` like any other change. |
| `qa_setup` | Commands that prepare QA (builds). They may not change tracked files. A command that fails makes QA fail at that commit. Their timeouts together may be at most 3300 seconds. |
| `deny_list_env` | Environment variables that hold a deny list: either the path of a file with one pattern per line, or the patterns themselves separated by `|` or newlines. Patterns are case-insensitive regular expressions. A pattern needs at least 3 characters; a shorter one stops the run with an error that does not show it. A value that contains `/` or starts with `~` or `.` is a path and must name a readable file; preflight stops when it does not. Put a pattern with `/` or a leading `.` in a file. Required when an oracle has a `source_env` (an oracle desk): the policy then needs at least one deny list variable, here or in an oracle's own `deny_list_env`. An oracle with only fixtures and checks needs none. |
| `oracles` | Several oracles, for shared code such as a kit used by more than one radio family: `[{id, source_env, fixtures, checks, deny_list_env}]`. Replaces `oracle`, `oracle_checks` and `oracle_fixtures`; see [Several oracles](#several-oracles). |
| `oracle` | `{enabled, source_env}`. `source_env` names the variable that holds the oracle source: a local directory, or a repository reference (`owner/repo[@ref]` on GitHub, or a git URL ending in `.git`, optionally `@ref`). The policy names only the variable; the value lives in `~/.archon/.env`. |
| `spec_file`, `requirement_pattern` | Default `SPEC.md` and `R\d+[a-z]?`. `spec_file` is a path inside the repository. `requirement_pattern` is a regular expression without capture groups: each whole match is one ID, so write a group as `(?:...)`. |
| `max_rounds` | 1–8, default 4. |
| `max_qa_retries` | 0–4, default 2. QA-only retries (QA left requirements untested, the candidate is unchanged). They do not use up `max_rounds`. |
| `approve_over_requirements`, `approve_over_affected_paths` | Default 15 and 40 (0–20 and 0–200). Raised from 8 and 15 after 16 of 25 specifications went to the owner for size alone (#82). A specification with more requirements, or with more entries in `affected_paths`, needs the owner's approval; the review states the size. |
| `publication` | `pull-request` (default), `push` or `none`. |
| `seed_sources` | Registered Archon projects this project may seed from (run inputs `seed` and `seed_paths`): a full key (`owner/name`), or the name alone when exactly one registered project has it, so that the tracked policy need not name the owner. Empty or missing: no seed. |
| `stack` | Default `true`: stack on the last PR of the open `rcf-deliver` PR stack. Several independent stacks stop the run at init; set `target_ref`. |
| `target_remote`, `target_branch` | Default `origin`, `main`. |
| `allow_device_access` | Default `false`: no command gets device access. Leave it `false` and use `radio` instead. |
| `radio` | One radio: `{port_env, setup, checks: [{id, argv with {port} and optionally {out}, timeout_seconds, writes, operator}], lock_wait_seconds}`. See [Physical radio](#physical-radio). Needs oracle checks. The timeouts of all radio checks (default 600 each) and every `lock_wait_seconds` (default 1800) together may be at most 21300 seconds. |
| `radios` | Several radios on several ports: a list of the same objects, each with an `id`. Replaces `radio`. |
| `min_free_gb`, `max_worktrees` | Default 20 and 30. Whole numbers. |
| `required_tools` | Executables preflight must find: a list of names. |

## Run

```sh
archon --cwd /path/to/project workflow run rcf-deliver "Describe the change"
archon workflow approve RUN_ID "decision"   # specification gate, when asked
archon workflow abandon RUN_ID              # after an escalation, to remove the worktree
```

Follow runs with `archon workflow attention --notices --since 24h`, run in the project's checkout. From elsewhere, add `--project <owner/name>`, or `--all` for every project: without either, the command lists only the current directory's project. Besides the waits (specification review, path review, radio session, escalation), each run posts one notice per event, labelled `stage`, `status` and, for rounds, `round`:
- the specification decision;
- each round's verdict;
- the publication, with the PR link;
- the escalation.

A notice says what happened in status words and counts. It never carries oracle content or file contents. A resumed node does not repeat a notice, and a notice that cannot be sent never fails a gate.

To continue an escalated run, start a new run from its kept branch: `--input target_ref=refs/heads/<branch>`. Init checks that the ref exists and decides the PR base. If the branch is on the remote, the PR goes to it. If it exists only here, the PR goes to `target_branch` and carries that branch's commits; the rounds then merge the current `target_branch`, as for any run, so the candidate contains it, including its owner changes to protected paths. The specification review then asks for approval and says so, and the PR body names the branch and the number of carried commits. The leak filter scans every commit the PR carries.

**Reuse of an approved specification (`reuse_spec=<run ID>`, with `target_ref`).** Init checks the earlier run before any agent starts, in `Gates.reuse_spec`:

1. The run's state document `rcf/orders/<run ID>` exists in this project (state is per project) and records an `approved_spec_digest` and who approved (`approval`).
2. `approved-spec.json` of that run, read with `archon workflow artifacts <run ID> approved-spec.json`, hashes to that digest.
3. The specification gate runs again on it with the current policy and spec file: spec IDs, protected paths, safety rules, size limits, the leak filter, and the owner's text. The derived `safety` and `radio_checks` must equal the approved ones. Paths the owner approved later must not be protected now.
4. Every reason for owner approval that the gate gives now must be among the reasons the earlier run recorded in its `spec_check` state. The PR-carry reason is excluded: the owner chose it with `target_ref`. A new reason stops the run; the owner starts it again without `reuse_spec`. A reuse never opens an approval wait and never replaces a decision.

On success the gate writes the same `approved-spec.json` (same digest, with `owner_decision` and `path_approvals`), records `approval.reused_from` and the PASS decision, and adds a note to `00-specification.md`. `spec-decide` then returns PASS in the first iteration, so the `specification`, `spec-check` and `spec-review` nodes are skipped by their existing `when` and dependencies. Any refusal fails the `init` node with its reason.

Evidence is in the run's artifacts: `00-specification.md`, `approved-spec.json`, `oracle/`, `rounds/<n>/` (brief, checkpoint, check logs, QA tests and results, verdict), `pr-body.md`, `publication.json`.

Check results bind to the commit and to the git-ignored files in the run checkout, such as build output and caches. A check can pass or fail because of such a file. The gate keeps them on purpose, for speed, and does not clean them between rounds.

## Reuse of Archon's bundled workflows

| Bundled | Use in v2 | Reason |
| --- | --- | --- |
| Engine: DAG, loops, waits, child runs, state, artifacts, sandbox, subagents | Used directly | |
| `archon-implement` | Not used | It commits, installs dependencies and runs without a sandbox, and none of that can be switched off by input. v2's implementer adds the device sandbox, protected paths and the opus rule. |
| `archon-validate` | Not used | An agent discovers its checks. v2 runs the policy's checks deterministically, without device access. |
| `archon-review-block` | Not used today | It could be composed before publication. With an empty scope and no open PR for the branch, it reviews the uncommitted changes and the commits ahead of the merge-base, and posts nothing. With a PR as scope it posts its report as a PR comment, which would bypass the outbound leak filter. |
| `archon-pr` | Not used | An agent node chooses the PR base and writes the title and body. That would bypass the outbound leak filter and the base the gate decides. |
| `archon-deliver` | Not used | It opens a draft PR before its review. v2 publishes only after its gates pass. |
| `archon-worktree-cleanup`, `isolation cleanup --merged` | Used after merges | |
