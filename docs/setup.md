# Setup: machine, product repository, oracle repository

The setup checklists for the machine and a product repository, where to find the oracle repository checklist, and how to update Archon or the pack.
Each step is one action. Machine values stay on the machine; repository values are in the policy file.

**Contents**

- [Machine setup](#machine-setup)
- [Product repository setup](#product-repository-setup)
- [Oracle repository setup](#oracle-repository-setup)
- [Merge queue step (pack repositories)](#merge-queue-step-pack-repositories)
- [Update Archon or the pack](#update-archon-or-the-pack)
- [See also](#see-also)

## Machine setup

The diagram shows which process runs where, and which credential names live where.

```mermaid
flowchart TD
  subgraph host["Archon host"]
    serve["archon serve"]
    wake["wake watcher (token mode only)"]
    env["~/.archon/.env: FACTORY_SIGNING_CONFIG, FACTORY_GH_TOKEN or GitHub App settings, FACTORY_BENCH_*, FACTORY_ORDER_LOGINS, deny lists, oracle and data folder variables"]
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
  serve <-->|"gh and git: App tokens from Archon's helper, or FACTORY_GH_TOKEN"| github
  serve -->|"SSH key login"| jobs
  serve -->|"SSH"| radio
  jobs <-->|"share"| agent
  signers --> agent
```

1. [ ] **Install Archon.** Archon 0.21.x with the Claude provider, logged in, and Claude Code 2.1.327 or newer. The manifest and preflight accept no other minor version. To upgrade it, see [Update Archon or the pack](#update-archon-or-the-pack).
2. [ ] **Check the platform.** macOS or Linux. Linux needs bubblewrap (`bwrap`) with unprivileged user namespaces, for the agent sandbox and for the device isolation of gate commands; preflight refuses to run without it.
3. [ ] **Install the pack.** Install a release, or link a checkout for development:

   ```sh
   archon plugin add oe1ebg/radio-cps-factory@v1.0.0                           # runs as oe1ebg/radio-cps-factory:rcf-deliver
   archon plugin add oe1ebg/radio-cps-factory/packs/radio-cps-refresh@v1.0.0   # runs as oe1ebg/radio-cps-refresh:rcf-refresh
   python3 tools/rcf_release.py --dev                                           # runs as rcf-deliver and rcf-refresh, from this checkout
   ```

   The refresh pack is only for repositories with `refresh_prs: true`; install it where you want `rcf-refresh`.
   `archon plugin add` reads public repositories only. For a private repository, link the checkout, or install a signed tag with `python3 tools/rcf_release.py v1.0.0`. Use one of the two, not both.

4. [ ] **Make an automation signing identity,** separate from any human key: an unencrypted ed25519 key with mode 0600, described in an `identity.json` (`name`, `email`, `private_key`, `public_key`, `allowed_signers`). A signature proves which identity committed, not that anyone approved.
5. [ ] **Write the machine settings.** In `~/.archon/.env`: `FACTORY_SIGNING_CONFIG=<path to identity.json>`, each deny-list variable, each oracle source variable and each oracle runner variable your project policies name. Optional: `FACTORY_ORDER_LOGINS=<login>[,<login>…]` limits who may add an order label. The binding script (`tools/factory_bindings.py`) then passes the list to `archon pack bindings --labellers`, which sets that list as `labellers` on every label binding, so a label added by any other account starts no run. Leave it unset to let anyone who can label the repository start a run.
6. [ ] **Choose the gates' GitHub credential:** a GitHub App (recommended), or the token of an automation account. Set one of the two, never both: with both set, preflight stops and says to keep one.

   **GitHub App (recommended).** Archon 0.19 gets a short-lived installation token for each run's repository; the gates take a fresh one from Archon's credential helper (a loopback source that checks a per-run secret) before every call, so a node that runs for hours never uses an expired token. PRs and comments show as `<slug>[bot]`.

   - Create one App for the machine, with no webhook, and these permissions: Contents, Pull requests, Issues and Workflows read and write; Checks, Commit statuses and Actions read.
   - Install it on every repository the gates act on, and on each oracle repository that an oracle source variable names. Set it to install on any account: a second GitHub account installs the same App, and both act as the same `<slug>[bot]`.
   - One App per machine: the App that `archon serve` loads from `~/.archon/.env`. An App set in a project's `.archon/.env` is not supported for pack runs in Archon 0.19.
   - Keep the App's private key in a file with mode 0600 outside every project. In `~/.archon/.env` set `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_PATH=<key file>` (or `GITHUB_APP_PRIVATE_KEY`), `GITHUB_APP_SLUG=<slug>` and `HOST=127.0.0.1`. The pack does not assume Archon's default slug, so `GITHUB_APP_SLUG` must be set. `WEBHOOK_SECRET` is not needed for run credentials. Do not set `GH_TOKEN` or `GITHUB_TOKEN` in `~/.archon/.env` beside the App settings: Archon 0.19 refuses to start.
   - Leave `FACTORY_GH_TOKEN` unset.
   - Only `archon serve` gives a run the credential source, and only to the runs it executes. These starts work: a label or event binding whose source the server observes, a run-ended binding after a run in the server, the Console, and a paused run that continues in the server.
   - The App has no webhook, so the GitHub source polls. A polling source reads added labels, opened issues, and the checks and reviews that an item waits for. It never delivers `pr.lifecycle`, and `archon event list` shows a binding on that event with "nothing starts it". That is why the merge queue step starts from a run-ended trigger after the Software Factory's land run, and its three event bindings were removed, not kept as webhook-only ([Merge queue step](#merge-queue-step-pack-repositories)).
   - A run that a CLI process executes has none: preflight stops, names the case, and tries no other credential. The cases are `archon workflow run`, every timer (`archon trigger fire`, which a timer from `archon trigger schedule install` or `archon pack bindings --apply --schedule` runs) and the wake watcher. Archon 0.19 has no way for a timer to hand its start to the server.
   - Approve, reject, answer and resume a run through `archon serve`, not the CLI ([Continue a run](#continue-a-run)).
   - Run `archon serve` as a service that the OS restarts (a launchd agent or a systemd user unit); Archon 0.19 installs none for it.
   - Do not install the wake watcher job: the server observes the sources and wakes paused runs itself.
   - Install no timer for a pack binding, in particular not the refresh pack's `refresh-schedule` ([intake](intake.md#setup-for-a-target-repository), step 3).
   - The remote must be an HTTPS URL on `github.com`: Archon's helper answers only there.
   - A machine git config must not override Archon's credential helper on run branches: no `url.*.insteadOf` rewrite to SSH and no credential settings in a project's local git config.
   - Preflight records the App's login as `forge_login` (`<slug>[bot]`) and reports a forge that acts as another account. It reads the login through GraphQL, because an installation token cannot read the user endpoint.
   - Commits stay signed by the automation identity (`FACTORY_SIGNING_CONFIG`): an App holds no signing key, and merge queues refuse unverified commits.
   - A run's token reaches only the run's own repository. Oracle clones mint their own read-only token and every other call targets the run's repository, so `githubApp.tokenRepositories` in `~/.archon/config.yaml` matters only for a folder project (a project that is not a repository). The pack expects no oracle repository to need an entry there; this is not yet checked on an upgraded machine (#334).
   - Other repositories: seeds and data folders are local and need no token. An oracle source given as a repository reference gets a read-only token for exactly that repository, taken only for that fetch, and only when an oracle `source_env` variable names the repository. In App mode the reference must be `owner/repo` or an `https://github.com` URL; an SSH or other git URL is refused. Any other repository gets no token, and the run stops with a reason that names the setting to add.
   - Archon gives every node the installation token, the run's credential source and its secret, and the App settings. The gates remove `GH_TOKEN`, `GITHUB_TOKEN`, `ARCHON_GIT_CREDENTIAL`, `ARCHON_GIT_CREDENTIAL_PORT`, `ARCHON_GITHUB_APP_REPO` and the App key variables from every command they run, and blank them in the agents' settings; the key file is denied to agents and checks. The credential source answers only with the run's secret, which no check or agent can read.
   - `tools/rcf_ready.py` and `tools/rcf_refresh.py` run outside a run, where Archon serves no token. In App mode (`GITHUB_APP_ID`, the key variable and `GITHUB_APP_SLUG` from the shell, else from `~/.archon/.env`; the shell wins per name; a token and App settings together are refused, naming the file only if it supplied one of them; an existing file that cannot be read is refused) each mints a token for exactly the project's repository with only the permissions it needs, and uses it for every gh, git and archon forge call. It needs the App installed on that repository.
   - Claude Code must be 2.1.334 or newer where Archon runs one you installed; `rcf-analyze` has an `mcp:` node, which fails below 2.1.326.

   **Automation account token** (optional).

   - `FACTORY_GH_TOKEN=<token of the automation account>`.
   - Without it, the gate pushes and calls `gh` with the credential that the machine's git and gh find first, which can be a person's login. Typed forge calls use the credential of Archon's forge (next step), and the two accounts are not compared.
   - With it, every push, fetch and `gh` call of the gate uses this token and no other credential.
   - The pack is tested with a classic token with the scopes `repo` and `workflow`; the account needs write access to the project.
   - A run branch based on an older target can carry changes under `.github/workflows/`, and GitHub refuses that push from a token without the `workflow` scope.
   - The remote must be an HTTPS URL; preflight reports an SSH remote as a problem.
   - Preflight reads the account's login once and records it in `preflight.json` as `forge_login`; it reports a token that gh refuses.
   - Archon's forge credential (next step) must belong to this account; preflight records the forge's account as `forge_actor` and reports another one as a problem.

7. [ ] **Set up Archon's forge** (for `publication: "pull-request"`). The gate opens, comments and marks PRs through `archon forge`.

   - Install the forge plugin for GitHub: `archon plugin add coleam00/Archon/plugins/forge-github@v0.21.0`. Without it, preflight fails.
   - With the automation account's token, name it in `~/.archon/config.yaml`:

     ```yaml
     forge:
       hosts:
         github.com:
           plugin: github
           token_env: FACTORY_GH_TOKEN
     ```

   - Without that token, and with App mode, leave out this entry (Archon ignores it for App tokens): the plugin then finds a credential itself, for example the login of `gh`.
   - Check it: `archon forge check --data '{"operations":["actor.self","pr.create"],"host":"github.com"}'`. The answer names the credential's source as `credentialSource`.
8. [ ] **Restart after every change.** After a change to `~/.archon/.env` or to the providers (`archon provider add …`), restart `archon serve` and, in token mode, the wake watcher (`archon workflow wake --watch`), while no run is active. A running server reads that file only when it starts, and approved runs continue in the server.
9. [ ] **For the bench** (only for `rcf-bench`, bench sessions and remote radio checks): set the [bench machine settings](bench.md#machine-settings-archonenv), make the [job signing key](bench.md#job-signing-key) and [set up the VM](bench-agent.md#set-up-the-vm-once).
10. [ ] **For analysis** (only for `rcf-analyze`): set the data folder variable and pull the rea-container image by its digest ([Machine](analyze.md#machine)).

### The plugin and its entrypoints

The repository holds two packs.

- The repository root is the delivery pack: `archon-plugin.json` declares the entrypoints `rcf-deliver`, `rcf-oracle`, `rcf-bench`, `rcf-analyze`, `rcf-triage`, `rcf-land-queue` and `rcf-item-title` (each named like its workflow, so `.pack/pack.yaml` can bind it); folders without a workflow YAML (`tests/`, `docs/`, `tools/`) are not loaded.
- `packs/radio-cps-refresh/` is the refresh pack with the entrypoint `rcf-refresh` and its two bindings. A pack binding may name only its own pack's workflows, and `archon pack bindings --apply` registers a pack's whole set, so the refresh bindings are in their own pack: register them only where `refresh_prs` is true.
- Each pack holds its own copy of `.shared` and of `profiles/`, because a pack is installed alone.

An installed release runs as `oe1ebg/radio-cps-factory:rcf-deliver` and `oe1ebg/radio-cps-refresh:rcf-refresh`; a linked checkout or a signed tag runs as `rcf-deliver` and `rcf-refresh` ([Machine setup](#machine-setup), step 3).

- A run freezes the pack it starts with, so an install or update affects only new runs.
- The pack does not include Archon's bundled workflows, so it works installed as well as linked.

### Where machine settings go

- Machine settings, the App's settings included, go in `~/.archon/.env` (steps 5 and 6 of [Machine setup](#machine-setup)).
- Agents and the commands the gate runs cannot read that file.
- For a repository reference, the oracle desk keeps one clone per oracle under `~/.archon/radio-cps-factory/oracles/`, fetches it before each run and checks out the reference detached.
- That clone is outside every project repository and is reused, so it leaves nothing behind.
- Set them there, not only in your shell: after an approval the run continues in the Archon server, which does not see your shell's variables.
- Neither the oracle path nor its repository reference appears in a project repository.

### Continue a run

A run that waits for the owner (a `wait:` node: approve or reject) or that failed (resume) continues in the process that continues it.

- A wait is answered by its ref, `<run>:<occurrence>`. `archon workflow attention <run>` lists the ref and the choices the wait accepts (`approve`, `reject`).
- **App mode:** continue it through `archon serve`, in its Console or with its API on the server's address (`HOST` and `PORT` of `~/.archon/.env`; port 3090 by default). The bodies are JSON:

  ```sh
  curl -X POST -H 'Content-Type: application/json' -d '{"ref":"REF","choose":["approve"]}' http://localhost:3090/api/attention/answer
  curl -X POST -H 'Content-Type: application/json' -d '{"ref":"REF","choose":["reject"],"text":"what to change"}' http://localhost:3090/api/attention/answer
  curl -X POST -H 'Content-Type: application/json' -d '{"run":"RUN_ID"}' http://localhost:3090/api/run/resume
  ```

- A reject of a deliver specification needs `text` to get a reworked specification. Without `text`, the reject stops the run.
- In App mode, `archon workflow answer` and `archon workflow resume` continue the run in the CLI process, which has no credential source. The run then fails at its first GitHub call: `request` cannot read the issue (`issue_unreadable`), or `publish` cannot push. Resume such a run through the server.
- **Token mode:** the CLI commands work: `archon workflow answer --ref <ref> --choose approve`, `archon workflow answer --ref <ref> --choose reject --text "what to change"`, `archon workflow resume --run <run>`.
- `archon workflow abandon --run <run>` and `archon workflow attention` make no GitHub call and work in both modes.
- The run's issue comments and failure errors name the way of the machine's mode.

### Start a run through the API

In App mode, a run that needs inputs (for example `target_ref` and `reuse_spec` of `rcf-deliver`) starts through `archon serve`: a label passes only the issue, and a run that the CLI starts has no credential source.

`POST /api/run/start` starts the run and returns it. `project` is the project's id, name or key (`archon project list`). Every value in `inputs` is a string.

```sh
curl -X POST -H 'Content-Type: application/json' \
  -d '{"workflow":"rcf-deliver","project":"OWNER/NAME","message":"Same request as before","inputs":{"target_ref":"refs/heads/BRANCH"}}' \
  http://localhost:3090/api/run/start
```

- Archon cuts the run's branch for such a run (`archon isolation list` shows it). With publication `pull-request`, `init` of `rcf-deliver` and `preflight` of `rcf-analyze` put the checkout on the run's branch, `archon/task-<workflow>-<first 8 characters of the run ID>`. If the branch cannot be created, the run stops before an agent starts.
- Archon records the branch it cut, so it refuses to adopt such a run (`--adopt`, the body field `adopt`). Continue a deliver run with a new run and `target_ref` set to its run branch ([Continue an escalated run](deliver.md#continue-an-escalated-run)).

## Product repository setup

The repository that `rcf-deliver` changes.

1. [ ] **Add the descriptor** `.archon/factory.json` with `"profile": "product"` and the project's own values: checks, protected and safety paths, oracles with their fixtures and conformance checks, the names of the deny-list and oracle variables, and `leak_allow`, a short list of callsign-shaped tokens (test data, say) that owner text and PR text may hold. This is the only factory file of the project besides its `AGENTS.md`; the pack's profile fills in the defaults ([Profiles](profiles.md)).
   - It never holds an oracle path, a repository reference, a URL or a deny-list term; the schema refuses them.
   - Every key is in [Project policy](policy.md#project-policy-archonradio-cps-factoryjson); how the descriptor and the profile merge is in [Descriptor and profiles](policy.md#descriptor-and-profiles).
   - A project that still has `.archon/radio-cps-factory.json` keeps working with that file alone. Never keep both: the run stops with `policy_two_sources`.
2. [ ] **Protect the descriptor.** The merged policy always protects `.archon/factory.json`; with the old file, list that file in `protected_paths`.
3. [ ] **Set each variable the policy names** in `~/.archon/.env`, then restart ([Machine setup](#machine-setup)).
4. [ ] **Say how CI works.** The project's CI must run on draft PRs. For a repository without CI, set `ci_checks: false` ([Publish](architecture.md#10-publish)).
5. [ ] **Keep the oracle's tool names out of tracked files,** when needed: an oracle's `runner_env` names the variable that holds the oracle's own command. The gate runs it in the project checkout, only where a check of that oracle holds the argument `{oracle_runner}`. A check that names `{oracle}` also gets the path of a temporary copy of the oracle ([`oracle_checks` and `oracles`](policy.md#project-policy-archonradio-cps-factoryjson)).
6. [ ] **Start work from issues,** optional: create the labels, then register the bindings with `tools/factory_bindings.py --owner <owner> --run-as <user-id>` ([Binding script](profiles.md#binding-script)). It binds the delivery pack, and the refresh pack only with `refresh_prs: true`. The steps it replaces are in [Setup for a target repository](intake.md#setup-for-a-target-repository).
7. [ ] **Check it.** Start one run ([Start a run](deliver.md#start-a-run)). Preflight names every problem before an agent starts.

## Oracle repository setup

The repository that holds the reverse-engineering oracle, where `rcf-bench` and `rcf-analyze` run.
Its checklists, for the workflows, CI, labels, bindings and the machine, are in [Set up an oracle repository](oracle-repo-setup.md).

## Bind repositories

`tools/factory_bindings.py` registers the bindings of every repository of an owner that has `.archon/factory.json` on its default branch, and retires the bindings of one that lost it. Without `--apply` it only prints its plan. A plan needs `--run-as <user-id>`: without it the tool stops before the first repository and names the option. `archon trigger whoami` prints the id. Run it by hand, plan first, or from the host's scheduler:

```sh
python3 tools/factory_bindings.py --owner <owner> --run-as <user-id>
python3 tools/factory_bindings.py --owner <owner> --run-as <user-id> --apply
```

```cron
*/30 * * * * cd /path/to/this/checkout && python3 tools/factory_bindings.py --owner <owner> --apply
```

The pack installs no timer. Details, and what the tool refuses, are in [Profiles](profiles.md#binding-script).

## Merge queue step (pack repositories)

In a repository whose default branch requires the merge queue, the Software Factory's direct merge is refused. The delivery pack's workflow `rcf-land-queue` then puts a factory pull request that the land policy allows into the queue after a maintainer's approving review. `archon serve` runs it as the factory's GitHub App when the Software Factory's land run on the repository ends `stop` ([Merge queue step](profiles.md#merge-queue-step)). Its setup, by the repository owner and the operator of the Archon host:

1. [ ] **Keep the merge queue** in the ruleset of the default branch, with the required checks and the merge method the repository wants (this one: merge). The step passes no merge method and leaves the checks and the merge to the queue.
2. [ ] **Turn the step on** in the repository's `.archon/factory.json`: `"merge_queue": true`. The step needs `land_gate: policy`, from the profile (every Software Factory profile sets it) or the descriptor.
3. [ ] **Run the gates as the App** on the Archon host ([Machine setup](#machine-setup), step 6), with `GITHUB_APP_SLUG` in `~/.archon/.env`: the binding script writes `<slug>[bot]` into the trigger. The App needs Contents and Pull requests read and write on the repository, as App mode already asks; reading an approver's permission needs only the Metadata read access every App has.
4. [ ] **Bind it:** run `tools/factory_bindings.py --owner <owner> --apply --host <trigger host>` ([Binding script](profiles.md#binding-script)). The repository's line reads `bound`, and the trigger `radio-cps-factory-<owner>-<name>-land-queue-after-land` is in `~/.archon/triggers`. No event binding starts `rcf-land-queue`; those left by the step's earlier event bindings are removed. `archon trigger check` lists the trigger under `runEnded` with no problems. Without `GITHUB_APP_SLUG` the line carries `app_login_unset` and the step is not bound; with `land_queue_refused` Archon did not accept the trigger and nothing of it is installed.
5. [ ] **Remove what the old GitHub Actions step needed,** where it is still set: the repository variables `FACTORY_APP_LOGIN` and `FACTORY_LAND_POLICY` are no longer read, and "Allow auto-merge" is no longer needed. Check that no open factory pull request still has auto-merge armed from the old step.
6. [ ] **Check it** on the next factory pull request: approve it at its head with green checks and answer `land` on the land stage's ask. The land run ends `stop` on GitHub's refusal, an `rcf-land-queue` run starts in `archon serve`, its `sync` node shows `"action": "queued"`, the pull request's timeline shows it added to the merge queue by the App, the queue runs `ci` on `merge_group`, and the pull request shows as merged by the queue. Do not answer the land stage's ask with `drop` or `reshape` ([limits](profiles.md#merge-queue-step)). Check the `ci` run of the push to `main`. The live check also finds out the following; record the answers in this section and in [Merge queue step](profiles.md#merge-queue-step):
   - whether the App's installation token may call `enqueuePullRequest` with `expectedHeadOid` and read the collaborator permission, so the run did not stop on an error;
   - whether the queue entry started a `merge_group` run of `ci`;
   - what the land ask's `land` answer does on a pull request that is already merged;
   - whether `archon item merge-record --project <owner>/<name> --item <key> --change <pull request URL> --at <ISO time> --commit <merge commit>` takes the item to `landed` and starts the after-merge check.

A refusal shows only in the output of the run's `sync` node, as reason codes.

## Update Archon or the pack

Update only while no run is active, in this order:

1. **Drain.** A hold keeps new runs from starting, from any source, while running and paused runs go on. Pending runs count too.

   ```sh
   archon hold set --install
   archon workflow runs --all --status running   # repeat for pending and paused; wait until all three are empty
   ```

   Stop the wake watcher (token mode only), and back up the Archon database.
2. **Upgrade Archon** (stop `archon serve` first): `brew upgrade coleam00/archon/archon`, or the install method you used.
3. **`archon provider add claude`**, again after every Archon upgrade. Run `claude update` when Claude Code is older than 2.1.327: Archon 0.21 refuses a Claude node on it.
4. **Update the forge plugin:** `archon plugin update coleam00/Archon/plugins/forge-github`.
5. **Clean the settings** (from 0.18 to 0.19): remove `ARCHON_PORT` from `~/.archon/.env` and the shell profile. In App mode remove `GH_TOKEN` and `GITHUB_TOKEN` from them too (Archon 0.19 refuses to start with both), and `WEBHOOK_SECRET` if only runs used it.
   From 0.19 to 0.20: `archon serve` binds `127.0.0.1` unless `HOST` is set; `BETTER_AUTH_URL` is replaced by `ARCHON_PUBLIC_URL`; a project's `.archon/.env` cannot set `ARCHON_HOME`, `PATH` or the GitHub App keys. Agent nodes get an empty `ARCHON_HOME` and the home in `ARCHON_INSTALL_HOME`; the gates read both.
   From 0.20 to 0.21: Archon no longer reads the sources file that `ARCHON_WEBHOOK_SOURCES` names, so no label starts work until you move it:

   ```sh
   archon event move --dry-run
   archon event move
   ```

   The move writes each event source and binding to a file of its own in `~/.archon/events`, renames the old file to `<file>.moved`, and removes the variable from `~/.archon/.env`. Remove `ARCHON_WEBHOOK_SOURCES` from the service definition of `archon serve` and from the shell profile yourself. A source with a webhook needs a poll interval too: `archon event source set <id> --every 180`.
6. **Update the pack.** In a linked checkout: `git pull --ff-only`, then `python3 tools/rcf_release.py --dev` again, which also creates the link of the refresh pack. For installed packs: `archon plugin update` for `oe1ebg/radio-cps-factory` and for `oe1ebg/radio-cps-factory/packs/radio-cps-refresh`.
7. **Labels.** The label of `rcf-triage` is now `factory:triage` (it was `archon-triage`). Create it with `tools/rcf_labels.py` in each repository that bound `rcf-triage`, and move the waiting issues to it. The `archon-*` labels of the retired SDLC pack are no longer in the palette, so `tools/rcf_labels.py` does not create them again; you can delete them from each repository.
8. **Register the bindings** (`tools/factory_bindings.py` prints the plan, then again with `--apply`; [Bind repositories](#bind-repositories), [Setup for a target repository](intake.md#setup-for-a-target-repository)). The plan and `--apply` need `--run-as <user-id>` (the Archon user the runs act as). It never uses `--force`. `archon_refused` means Archon refused a call for the repository, and Archon's reason is on stderr. `binding_hand_written` means a file or an event binding without the pack's provenance is where the tool writes; stderr names it. From 0.20 to 0.21, run the tool after `archon event move`: the first `--apply` reads `bound` for every repository, because each file gets a digest and each moved event binding gets its provenance. Do not run `archon pack bindings --apply` for a Software Factory repository: it refuses the moved label bindings, whose launch inputs differ from the pack's. The refresh pack moved out of the delivery pack, so the delivery pack's apply drops the old refresh bindings; register the refresh pack again where `refresh_prs` is true, and in token mode reinstall its timer (in App mode install none).
9. **Check `githubApp.tokenRepositories`** in `~/.archon/config.yaml`. It should matter only for a folder project ([Machine setup](#machine-setup), step 6). On the first upgrade, check that no `rcf-deliver` run needs an oracle repository there: if one stops on an oracle token, add that repository and report it on #334.
10. **Reinstall the launchd jobs** (token mode; in App mode only `archon serve` runs as a service). `brew upgrade` removes the old version's Cellar path, and every job still names it: the wake watcher and each `archon trigger schedule` timer then exit with status 78 or 127, and nothing reports it. Reinstall the wake watcher with your own job file, and each timer from its binding file:

    ```sh
    archon trigger schedule remove --config <binding file>
    archon trigger schedule install --config <binding file>
    ```

    Check that no job still names the old path: `launchctl list | grep -i archon` shows no job with a non-zero status, and `grep -l Cellar/archon ~/Library/LaunchAgents/*.plist` names only the current version's path.
11. **Restart `archon serve` and, in token mode, the wake watcher** (`archon workflow wake --watch`).
12. **Check:** `archon doctor` (it also lists each model whose effort setting Archon 0.21 refuses), `archon event list` and `archon trigger check`.
13. **Withdraw the hold:** `archon hold withdraw --install` starts what the hold kept, in arrival order. Then resume the runs that failed because they lost access ([Continue a run](#continue-a-run)).

- Archon 0.19 removes the files of runs that ended more than 14 days ago: their artifacts directory (round records, check logs, QA tests, the approved specification), frozen workflow source and log.
- The run row and its events stay.
- `reuse_spec` can therefore only reuse a run that ended inside that window, and the run evidence on this machine lasts as long.
- To keep more, set `retention.days` in the Archon config (`false` turns retention off); `archon workflow cleanup --retention` lists what the next pass would free.

A pack that opens PRs through `archon forge` needs the forge plugin and, with `FACTORY_GH_TOKEN`, Archon's forge config for every project with `publication: "pull-request"` ([Machine setup](#machine-setup), step 7). Set it before you update such a machine.

Do not run an older Archon binary against the database afterwards: newer versions write record fields that older ones refuse.

## See also

- [Set up an oracle repository](oracle-repo-setup.md)
- [Project policy](policy.md)
- [Bench](bench.md) and [VM setup](bench-agent.md)
- [Analysis](analyze.md)
- [Issue intake](intake.md) and [issue labels](labels.md)
- [Glossary](glossary.md)
