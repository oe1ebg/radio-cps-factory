# radio-cps-factory

An [Archon](https://github.com/coleam00/Archon) 0.18 workflow pack that delivers changes to radio programming software (CPS) built from reverse-engineering oracles. One run takes one request to a signed branch and a pull request. It never merges and never force-pushes. Agents never access a device; the physical radio is used only in a session planned with the operator, after the change was validated against the oracle.

## What a run does

1. **Preflight**: Archon version, project policy, signing identity, deny lists, device isolation, oracle sources, disk space and worktree count.
2. **Baseline**: the project's checks and every oracle's checks run on the untouched base commit. A check that already fails stops the run before an agent starts, unless the issue names it as one the run repairs. A pass is stored per project and reused for the same commit, policy and oracle fixtures.
3. **Oracle desk**: protocol questions go to one read-only child run per oracle. Only answers that pass a deterministic leak filter come back.
4. **Specification**: requirements traced to the project's own spec IDs. The owner is asked for decisions, new dependencies, radio-safety changes, large orders and named failing baseline checks.
5. **Rounds**: a sonnet implementer with a sandboxed shell, and opus for the radio-safety part only, a signed commit, the project's checks and every oracle's conformance checks without device access, then independent QA.
6. **Radio session**, when the specification needs the real radio: the operator connects it and is present; the gate runs the policy's fixed radio checks with only the radio's port open.
7. **Publication**: a push without force and a draft pull request, after a leak check of the PR text. A checks gate then waits for the project's checks of the published commit, and marks the PR ready only when they all passed, the PR has no conflict and its base is the target branch. Otherwise it stays a draft.

Details: [docs/architecture.md](docs/architecture.md).

## Layout

The repository root is the plugin root.

```text
archon-plugin.json      manifest: entrypoints rcf-deliver, rcf-oracle, rcf-bench, rcf-analyze, rcf-triage and rcf-refresh (the workflow names)
.shared/rcf.py          every gate of rcf-deliver and rcf-oracle; hands bench_* actions to bench_gates.py, analyze_* to analyze_gates.py
.shared/leakguard.py    leak filter
.shared/bench.py        bench rules: bench policy, batch plan, job files, output check
.shared/remote.py       SSH to the bench host: commands, files, fetch, bench lock and queue
.shared/bench_gates.py  every gate of rcf-bench
.shared/intake.py       intake gate: the request from the run's message or from a labelled issue, and the fixed comments back on it
.shared/triage.py       every gate of rcf-triage: the routes the policy allows, the route gate, the classifier-failure check and the table of reason texts
.shared/refresh.py      the gate of rcf-refresh: keeps open factory PRs current with a signed merge of the target
.pack/pack.yaml         recommended trigger bindings: a label starts a workflow; rcf-triage's outcome starts the next one; a merge or a timer starts rcf-refresh
.shared/analyze.py      analysis rules: analyze policy, hypothesis format, grading, data folder manifest, open questions, result rules
.shared/analyze_gates.py every gate of rcf-analyze; runs rcf-bench's gates for its bench sessions
rcf-deliver/            entrypoint "rcf-deliver": one change, end to end
rcf-oracle/             entrypoint "rcf-oracle": oracle desk (child run, one per oracle)
rcf-bench/              entrypoint "rcf-bench": one approved batch of bench work in an oracle repository
rcf-analyze/            entrypoint "rcf-analyze": one analysis question in an oracle repository
rcf-triage/             entrypoint "rcf-triage": routes an issue with the label archon-triage to one of the three workflows above, or to the owner
rcf-refresh/            entrypoint "rcf-refresh": merges the target into the open factory PRs that are behind it (docs/architecture.md)
tools/ci.sh             the checks of AGENTS.md "Before you commit"; CI runs it on every PR and in the merge queue
tools/rcf_release.py    link this checkout or a signed tag (development, private repository)
tools/rcf_sweep.py      remove one project's leftover run worktrees, after saving their work
tools/rcf_ready.py      mark one project's draft PRs ready when their checks passed and they have no conflict
tools/rcf_refresh.py    merge the target into one project's open factory PRs, with rcf-refresh's rules
tools/rcf_labels.py     create or recolour the shared issue label palette in one repository (docs/labels.md)
tests/                  gate, filter, contract and tool tests
```

## Install

1. Archon 0.18.x with the Claude provider, logged in. The manifest and preflight accept no other minor version. To upgrade it, see [Update Archon or the pack](#update-archon-or-the-pack).
   macOS or Linux. Linux needs bubblewrap (`bwrap`) with unprivileged user namespaces, for the agent sandbox and for the device isolation of gate commands; preflight refuses to run without it.
2. Install a release, or link a checkout for development:

   ```sh
   archon plugin add oe1ebg/radio-cps-factory@v1.0.0   # runs as oe1ebg/radio-cps-factory:rcf-deliver
   python3 tools/rcf_release.py --dev                   # runs as rcf-deliver, from this checkout
   ```

   `archon plugin add` reads public repositories only. Use one of the two, not both.

3. An automation signing identity, separate from any human key: an unencrypted ed25519 key with mode 0600, described in an `identity.json` (`name`, `email`, `private_key`, `public_key`, `allowed_signers`). A signature proves which identity committed, not that anyone approved.
4. In `~/.archon/.env`: `FACTORY_SIGNING_CONFIG=<path to identity.json>`, each deny-list variable, each oracle source variable and each oracle runner variable your project policies name. Restart `archon serve` and the wake watcher (`archon workflow wake --watch`) after a change: a running server reads that file only when it starts, and approved runs continue in the server.

   Optional: `FACTORY_GH_TOKEN=<token of the automation account>`. Without it, the gate pushes and calls `gh` with the credential that the machine's git and gh find first, which can be a person's login. With it, every push, fetch and `gh` call of the gate uses this token and no other credential. The pack is tested with a classic token with the scopes `repo` and `workflow`; the account needs write access to the project. A run branch based on an older target can carry changes under `.github/workflows/`, and GitHub refuses that push from a token without the `workflow` scope. The remote must be an HTTPS URL; preflight reports an SSH remote as a problem. Preflight reads the account's login once and records it in `preflight.json` as `forge_login`; it reports a token that gh refuses.

## Configure a project

The project holds `.archon/radio-cps-factory.json`: checks, protected and safety paths, oracles with their fixtures and conformance checks, the names of the deny-list and oracle variables, and `leak_allow`, a short list of callsign-shaped tokens (test data, say) that owner text and PR text may hold. It never holds an oracle path, a repository reference or a deny-list term. See [Project policy](docs/architecture.md#project-policy-archonradio-cps-factoryjson). To set up a reverse-engineering repository, follow [Set up an oracle repository](docs/oracle-repo-setup.md).

## Run

```sh
archon --cwd /path/to/project workflow run oe1ebg/radio-cps-factory:rcf-deliver "Describe the change"   # installed
archon --cwd /path/to/project workflow run rcf-deliver "Describe the change"                         # linked
archon workflow approve RUN_ID "decision"     # when the specification needs the owner
archon workflow abandon RUN_ID                # a failed run you will not resume
```

Put everything the change needs into the request. The agents cannot open an issue tracker, and they must not read outside the project repository. A reference such as an issue number or another checkout gives them nothing. Paste the issue text, and the facts from other repositories, into the request. When something is missing, the specification stops with a question before code is written.

To give the agents source files of another project, for example code the change adapts, name a seed:

```sh
archon --cwd /path/to/project workflow run rcf-deliver "Describe the change" \
  --input seed=other-project@<full commit SHA> --input seed_paths='src/shell/**,schemas/*.json'
```

The seed project must be a registered Archon project, listed in the policy's `seed_sources`. Both the input and the list may name it by its full key or by its name alone; a name must fit exactly one registered project. Before any agent starts, the gate copies exactly the matching regular files at that commit, from git objects and never from a working tree, into the run's artifacts. The agents can read the copy but cannot change it. `seed.json` records the project, the commit and a sha256 per file. `finish` removes the copy, and so does a stop at the specification; `seed.json` stays. Any other cancelled run skips `finish` and keeps the copy in its run artifacts. The agents take only radio-neutral code from a seed. The diff leak filter and the deny lists apply as usual.

Before any agent starts, the baseline gate runs the project's checks on the untouched base commit. When a check already fails there, the run stops and names the check and its log.

For an order that repairs the target from an issue, name the failing checks in a line of the issue body ([docs/intake.md](docs/intake.md)):

```text
Baseline failing: audit
```

Only the named checks may fail on the base commit. The specification review asks you to approve them, the run is ready only when they pass, and the PR body names the repaired checks.

For a run that you start by hand, go on with the failing baseline:

```sh
archon --cwd /path/to/project workflow run rcf-deliver "Fix the failing check" --input baseline=continue
```

The run state then records the failing check IDs, and each round's brief names them. The checkpoint still decides every verdict. `continue` is the only value; leave the input empty otherwise.

To continue an escalated run, start a new run from its kept branch (`--input target_ref=refs/heads/<branch>`). By default the run writes a new specification. When the request has not changed, reuse the earlier run's approved specification and save the specification agent:

```sh
archon --cwd /path/to/project workflow run rcf-deliver "Same request as before" \
  --input target_ref=refs/heads/<branch> --input reuse_spec=<earlier run ID>
```

`reuse_spec` needs `target_ref`. At init, before any agent starts, the gate checks that the earlier run belongs to this project and that its `approved-spec.json` matches the approved digest in its run state. It then runs the specification gate on it again with the current policy and spec file. The run stops with the reason if any check fails, or if the current gate gives a reason for owner approval that the earlier approval did not cover. The baseline gate also stops the run, after it ran the checks, when a check named in the issue fails on the base commit and the earlier approval did not show it. In these cases, start the run without `reuse_spec`. A reused specification asks the owner nothing: the earlier approval, with the owner's text and path approvals, stands. The run's `00-specification.md` says so.

### Run a bench batch

In an oracle repository whose policy has a `bench` key, with the bench variables in `~/.archon/.env` ([docs/bench.md](docs/bench.md)):

```sh
archon --cwd /path/to/oracle-repo workflow run oe1ebg/radio-cps-factory:rcf-bench "What to capture or find out"   # installed
archon --cwd /path/to/oracle-repo workflow run rcf-bench "What to capture or find out"                         # linked
archon workflow approve RUN_ID          # run the batch exactly as shown; reject stops the run
```

The run pauses once, for the owner's approval of the whole batch. With `agents` in the policy, it then starts the VM and the VM agent the batch needs when they are not running ([VM agent start](docs/bench.md#vm-agent-start)). Then it waits for the VM agent without holding a process: a durable wait between status checks. The outputs, the command logs and the analysis stay in the run's artifacts (`archon workflow artifacts RUN_ID`); nothing is pushed.

### Analyse a question

In an oracle repository whose policy has an `analyze` key, with the data folder variable in `~/.archon/.env`, podman, and the rea-container image pulled by its digest ([docs/analyze.md](docs/analyze.md)):

```sh
archon --cwd /path/to/oracle-repo workflow run oe1ebg/radio-cps-factory:rcf-analyze "The question"   # installed
archon --cwd /path/to/oracle-repo workflow run rcf-analyze "The question"                         # linked
archon workflow approve RUN_ID          # a bench session, when a loop plans one; reject ends the loops
```

The run commits the docs and one data-free test on its branch only when every check passes with them. With the default `publication: "local"` it never pushes; with `"pull-request"` a gate pushes the signed commit and opens a draft PR, one analysis at a time per repository. What stays open is in the run's artifacts as `open-questions.json`. Each entry has a kind: `capture` and `bench_change` entries are work for the next session at the radio, `static` and `review` entries are desk work.

### Start a run from an issue label

The label `archon-triage` on an issue of the target repository starts `rcf-triage`. It routes the issue to `rcf-deliver`, `rcf-bench` or `rcf-analyze`, which then starts on the same issue, or it asks the owner. The labels `factory:deliver`, `factory:bench` and `factory:analyze` start their workflow directly. The issue's title and body are the request. Every approval stays in Archon. The run comments on the issue when it starts, before each approval and when it ends, with fixed text only; a delivery PR carries `Fixes #<n>`. Setup: [docs/intake.md](docs/intake.md).

## Maintain

```sh
python3 tools/rcf_release.py --dev      # once: link this checkout
```

Run the checks in [AGENTS.md](AGENTS.md#before-you-commit) before each commit.

### Update Archon or the pack

Update only while no run is active. A hold keeps new runs from starting, from any source, while running and paused runs go on:

```sh
archon hold set
archon workflow runs --all --status running   # repeat for pending and paused; wait until all three are empty
brew upgrade coleam00/archon/archon           # or the install method you used
archon provider add claude                    # again after every Archon upgrade
# restart archon serve
git pull --ff-only                            # in a linked checkout, to update the pack
archon hold lift                              # starts what the hold kept, in arrival order
```

Archon 0.18 removes the files of runs that ended more than 14 days ago: their artifacts directory (round records, check logs, QA tests, the approved specification), frozen workflow source and log. The run row and its events stay. `reuse_spec` can therefore only reuse a run that ended inside that window, and the run evidence on this machine lasts as long. To keep more, set `retention.days` in the Archon config (`false` turns retention off); `archon workflow cleanup --retention` lists what the next pass would free.

Do not run an older Archon binary against the database afterwards: newer versions write record fields that older ones refuse.

## License

MIT, see [LICENSE](LICENSE).
