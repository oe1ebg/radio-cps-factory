# Setup: machine, product repository, oracle repository

Three checklists, in the order you need them, and how to update Archon or the pack.
Each step is one action. Machine values stay on the machine; repository values are in the policy file.

**Contents**

- [Machine setup](#machine-setup)
- [Product repository setup](#product-repository-setup)
- [Oracle repository setup](#oracle-repository-setup)
- [Update Archon or the pack](#update-archon-or-the-pack)
- [See also](#see-also)

## Machine setup

The diagram shows which process runs where, and which credential names live where.

```mermaid
flowchart LR
  subgraph host["Archon host"]
    serve["archon serve"]
    wake["wake watcher"]
    env["~/.archon/.env: FACTORY_SIGNING_CONFIG, FACTORY_GH_TOKEN, FACTORY_BENCH_*, deny lists, oracle and data folder variables"]
    keys["automation signing key and FACTORY_BENCH_JOB_KEY file"]
    pack["pack: installed plugin or linked checkout"]
  end
  github["GitHub: issues, pull requests, checks"]
  subgraph benchhost["bench host (Linux)"]
    jobs["jobs folder and bench lock"]
    radio["radios on USB"]
    subgraph vm["Windows VM"]
      agent["VM agent"]
      signers["allowed signers file: public job key"]
    end
  end
  env --> serve
  env --> wake
  pack --> serve
  keys --> serve
  serve <-->|"gh and git, FACTORY_GH_TOKEN"| github
  serve -->|"SSH key login"| jobs
  serve -->|"SSH"| radio
  jobs <-->|"share"| agent
  signers --> agent
```

1. [ ] **Install Archon.** Archon 0.18.x with the Claude provider, logged in. The manifest and preflight accept no other minor version. To upgrade it, see [Update Archon or the pack](#update-archon-or-the-pack).
2. [ ] **Check the platform.** macOS or Linux. Linux needs bubblewrap (`bwrap`) with unprivileged user namespaces, for the agent sandbox and for the device isolation of gate commands; preflight refuses to run without it.
3. [ ] **Install the pack.** Install a release, or link a checkout for development:

   ```sh
   archon plugin add oe1ebg/radio-cps-factory@v1.0.0   # runs as oe1ebg/radio-cps-factory:rcf-deliver
   python3 tools/rcf_release.py --dev                   # runs as rcf-deliver, from this checkout
   ```

   `archon plugin add` reads public repositories only. Use one of the two, not both.

4. [ ] **Make an automation signing identity,** separate from any human key: an unencrypted ed25519 key with mode 0600, described in an `identity.json` (`name`, `email`, `private_key`, `public_key`, `allowed_signers`). A signature proves which identity committed, not that anyone approved.
5. [ ] **Write the machine settings.** In `~/.archon/.env`: `FACTORY_SIGNING_CONFIG=<path to identity.json>`, each deny-list variable, each oracle source variable and each oracle runner variable your project policies name.
6. [ ] **Add the token of the automation account** (optional).

   - `FACTORY_GH_TOKEN=<token of the automation account>`.
   - Without it, the gate pushes and calls `gh` with the credential that the machine's git and gh find first, which can be a person's login.
   - With it, every push, fetch and `gh` call of the gate uses this token and no other credential.
   - The pack is tested with a classic token with the scopes `repo` and `workflow`; the account needs write access to the project.
   - A run branch based on an older target can carry changes under `.github/workflows/`, and GitHub refuses that push from a token without the `workflow` scope.
   - The remote must be an HTTPS URL; preflight reports an SSH remote as a problem.
   - Preflight reads the account's login once and records it in `preflight.json` as `forge_login`; it reports a token that gh refuses.

7. [ ] **Restart after every change.** After a change to `~/.archon/.env` or to the providers (`archon provider add …`), restart `archon serve` and the wake watcher (`archon workflow wake --watch`), while no run is active. A running server reads that file only when it starts, and approved runs continue in the server.
8. [ ] **For the bench** (only for `rcf-bench`, bench sessions and remote radio checks): set the [bench machine settings](bench.md#machine-settings-archonenv), make the [job signing key](bench.md#job-signing-key) and [set up the VM](bench-agent.md#set-up-the-vm-once).
9. [ ] **For analysis** (only for `rcf-analyze`): set the data folder variable and pull the rea-container image by its digest ([Machine](analyze.md#machine)).

### The plugin and its entrypoints

The repository root is the plugin root: `archon-plugin.json` declares the entrypoints `rcf-deliver`, `rcf-oracle`, `rcf-bench`, `rcf-analyze` and `rcf-triage` (each named like its workflow, so `.pack/pack.yaml` can bind it); folders without a workflow YAML (`tests/`, `docs/`, `tools/`) are not loaded.

| Use | Install | Run |
| --- | --- | --- |
| Published release | `archon plugin add oe1ebg/radio-cps-factory@v1.0.0` (public repository only) | `archon workflow run oe1ebg/radio-cps-factory:rcf-deliver "…"` |
| Development, or a private repository | `python3 tools/rcf_release.py --dev`, or `python3 tools/rcf_release.py v1.0.0` for a signed tag | `archon workflow run rcf-deliver "…"` |

- Use one of the two on a machine, not both.
- A run freezes the pack it starts with, so an install or update affects only new runs.
- The pack does not include Archon's bundled workflows, so it works installed as well as linked.

### Where machine settings go

- Machine settings go in `~/.archon/.env`: `FACTORY_SIGNING_CONFIG` (the automation identity, see [Machine setup](#machine-setup)), `FACTORY_GH_TOKEN` (optional, the automation account's token), each deny list variable the policies name, and each oracle source and oracle runner variable.
- Agents and the commands the gate runs cannot read that file.
- For a repository reference, the oracle desk keeps one clone per oracle under `~/.archon/radio-cps-factory/oracles/`, fetches it before each run and checks out the reference detached.
- That clone is outside every project repository and is reused, so it leaves nothing behind.
- Set them there, not only in your shell: after an approval the run continues in the Archon server, which does not see your shell's variables.
- Neither the oracle path nor its repository reference appears in a project repository.

## Product repository setup

The repository that `rcf-deliver` changes.

1. [ ] **Add the policy file** `.archon/radio-cps-factory.json`: checks, protected and safety paths, oracles with their fixtures and conformance checks, the names of the deny-list and oracle variables, and `leak_allow`, a short list of callsign-shaped tokens (test data, say) that owner text and PR text may hold.
   - It never holds an oracle path, a repository reference or a deny-list term.
   - Every key is in [Project policy](policy.md#project-policy-archonradio-cps-factoryjson).
2. [ ] **Protect the policy file.** List it in `protected_paths`.
3. [ ] **Set each variable the policy names** in `~/.archon/.env`, then restart ([Machine setup](#machine-setup)).
4. [ ] **Say how CI works.** The project's CI must run on draft PRs. For a repository without CI, set `ci_checks: false` ([Publish](architecture.md#10-publish)).
5. [ ] **Keep the oracle's tool names out of tracked files,** when needed: an oracle's `runner_env` names the variable that holds the oracle's own command. The gate runs it for that oracle's checks, in a temporary copy of the oracle ([`oracle_checks` and `oracles`](policy.md#project-policy-archonradio-cps-factoryjson)).
6. [ ] **Start work from issues,** optional: create the labels and register the bindings ([Setup for a target repository](intake.md#setup-for-a-target-repository)). Only an oracle repository binds `rcf-triage` ([triage setup](intake.md#setup)).
7. [ ] **Check it.** Start one run ([Start a run](deliver.md#start-a-run)). Preflight names every problem before an agent starts.

## Oracle repository setup

The repository that holds the reverse-engineering oracle, where `rcf-bench` and `rcf-analyze` run.
A fuller guide is planned in [issue #237](https://github.com/oe1ebg/radio-cps-factory/issues/237).

1. [ ] **Add the policy file** `.archon/radio-cps-factory.json` with a [`bench` key](policy.md#bench-key-bench), an [`analyze` key](policy.md#analyze-key-analyze), or both.
2. [ ] **For analysis:** lay out the [data folder](analyze.md#data-folder-layout) and set the variable that `analyze.data_env` names.
3. [ ] **Choose where results go:** `analyze.publication` is `local` (default) or `pull-request`. With `pull-request`, one result PR is open at a time, and the run needs `gh` and push access ([Publication](analyze.md#publication)).
4. [ ] **For the bench:** set the bench variables and set up the VM ([Bench](bench.md)).
5. [ ] **When a product repository uses this oracle,** its policy names the source with `source_env`, and optionally the oracle's own command with `runner_env`. Oracle checks run on a temporary copy of the oracle.
6. [ ] **Say how CI works** when the repository also delivers with `rcf-deliver`: set `ci_checks: false` without CI.
7. [ ] **Start work from issues,** optional: create the labels and register the bindings ([Setup for a target repository](intake.md#setup-for-a-target-repository)).
8. [ ] **Check it.** Start one run: [analysis](analyze.md#run) or [bench batch](bench.md#run-a-batch). Preflight names every problem.

## Update Archon or the pack

Update only while no run is active. A hold keeps new runs from starting, from any source, while running and paused runs go on:

```sh
archon hold set
archon workflow runs --all --status running   # repeat for pending and paused; wait until all three are empty
brew upgrade coleam00/archon/archon           # or the install method you used
archon provider add claude                    # again after every Archon upgrade
# restart archon serve and the wake watcher
git pull --ff-only                            # in a linked checkout, to update the pack
archon hold lift                              # starts what the hold kept, in arrival order
```

- Archon 0.18 removes the files of runs that ended more than 14 days ago: their artifacts directory (round records, check logs, QA tests, the approved specification), frozen workflow source and log.
- The run row and its events stay.
- `reuse_spec` can therefore only reuse a run that ended inside that window, and the run evidence on this machine lasts as long.
- To keep more, set `retention.days` in the Archon config (`false` turns retention off); `archon workflow cleanup --retention` lists what the next pass would free.

Do not run an older Archon binary against the database afterwards: newer versions write record fields that older ones refuse.



## See also

- [Project policy](policy.md)
- [Bench](bench.md) and [VM setup](bench-agent.md)
- [Analysis](analyze.md)
- [Issue intake](intake.md) and [issue labels](labels.md)
- [Glossary](glossary.md)
