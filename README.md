# radio-cps-factory

An [Archon](https://github.com/coleam00/Archon) 0.20 workflow pack that delivers changes to radio programming software (CPS) built from reverse-engineering oracles.
One delivery run takes one request to a signed branch and, by default, a pull request. It never merges and never force-pushes.
Further workflows work in the oracle repository: they run bench batches at the radios and analyse the vendor material.
Agents never access a device; the physical radio is used only in a session planned with the operator, after the change was validated against the oracle.
Gates, written in code, decide; agents only propose.

**Contents:** [Overview](#overview) · [Start here](#start-here) · [I want to…](#i-want-to) · [Docs index](#docs-index) · [Install](#install) · [Run](#run) · [Maintain](#maintain) · [License](#license)

## Overview

![The factory: intake, bench, analysis and delivery, with the owner's approvals](assets/how-it-works.svg)

The picture is the short tour; the Console draws the same stations from [how-it-works.md](how-it-works.md).
The diagram below shows the workflows, where each runs, what it produces and where the owner acts.
A run that triage starts works in the repository of the issue. Only an oracle repository binds `rcf-triage` ([triage setup](docs/intake.md#setup)).

```mermaid
flowchart TD
  owner["Owner"]
  issue["issue with the label factory:triage"]
  triage["rcf-triage, in an oracle repository: routes the issue"]
  deliver["rcf-deliver, in a product repository or the issue's repository: one change"]
  oracle["rcf-oracle, child run: oracle desk"]
  bench["rcf-bench, in an oracle repository: one approved batch"]
  analyze["rcf-analyze, in an oracle repository: one question"]
  pr["signed branch, by default with a draft pull request"]
  artifacts["outputs in the run's artifacts"]
  result["result commit: local or draft pull request"]
  refresh["rcf-refresh, on a merge or a timer: merges the target into open factory PRs"]
  owner -->|"adds the label"| issue
  issue --> triage
  triage -->|"deliver"| deliver
  triage -->|"bench"| bench
  triage -->|"analyze"| analyze
  triage -->|"owner: starts nothing"| owner
  deliver --> oracle
  oracle -->|"filtered answers"| deliver
  deliver --> pr
  bench --> artifacts
  analyze --> result
  refresh --> pr
  refresh --> result
  owner -->|"approves specification, paths, radio session"| deliver
  owner -->|"approves the batch"| bench
  owner -->|"approves a bench session, decides on kept review findings"| analyze
  owner -->|"reviews and merges"| pr
  owner -->|"reviews and merges"| result
```

## Start here

| You are | Read |
| --- | --- |
| The owner or operator, who starts and approves runs | [I want to…](#i-want-to), then [Deliver a change](docs/deliver.md) |
| A maintainer of a target repository | [Setup](docs/setup.md), then [Project policy](docs/policy.md) |
| A contributor to this pack | [How it works](docs/architecture.md), [Maintain](#maintain), [AGENTS.md](AGENTS.md) |

## I want to…

| I want to… | Go to |
| --- | --- |
| Set up the machine | [Machine setup](docs/setup.md#machine-setup) |
| Set up an oracle repository | [Set up an oracle repository](docs/oracle-repo-setup.md) |
| Set up a product repository | [Product repository setup](docs/setup.md#product-repository-setup) |
| Start work on an issue | Add a [start label](docs/intake.md#what-the-pack-gives), such as `factory:deliver`; in an oracle repository, [`factory:triage`](docs/intake.md#triage-with-factorytriage) routes the issue |
| Approve a plan or spec | [the specification](docs/deliver.md#approve-the-specification), [a bench batch](docs/bench.md#run-a-batch), [an analysis bench session](docs/analyze.md#run); decide on [kept findings of an analysis review](docs/analyze.md#review) |
| Read a run's result | [delivery](docs/deliver.md#read-the-result), [analysis](docs/analyze.md#evidence-and-outputs), [bench batch](docs/bench.md#read-the-result) |
| Publish analysis results as PRs | [Publication](docs/analyze.md#publication) |
| Add a bench VM job | [Run a batch](docs/bench.md#run-a-batch); its VM steps name `program`, `version`, `model`, `optional` outputs and `inputs` ([Plan format](docs/bench.md#plan-format)) |
| Resume a stopped run | [delivery](docs/deliver.md#resume-or-abandon-a-run), [analysis loop](docs/analyze.md#interrupted-loop) |
| Keep open factory PRs current with their target | [Refresh of open PRs](docs/architecture.md#refresh-of-open-prs) |
| Find a policy key | [Project policy reference](docs/policy.md) |

## Docs index

| File | What it answers |
| --- | --- |
| [docs/setup.md](docs/setup.md) | How do I set up a machine and a repository, and update them? |
| [docs/oracle-repo-setup.md](docs/oracle-repo-setup.md) | What do I set up in an oracle repository, for the factory and for CI? |
| [docs/deliver.md](docs/deliver.md) | How do I run `rcf-deliver`, approve, read and continue a run? |
| [how-it-works.md](how-it-works.md) | What are the stations of the factory, and what does the Console's map and its cards count? |
| [docs/architecture.md](docs/architecture.md) | How does it work: the gates, the trust boundaries, devices, worktrees? |
| [docs/policy.md](docs/policy.md) | What does each policy key mean? How do a descriptor and a profile merge? |
| [docs/profiles.md](docs/profiles.md) | What is a profile, what does each kind hold, and how are repositories bound? |
| [docs/intake.md](docs/intake.md) | How does a label on an issue start and route a run? |
| [docs/analyze.md](docs/analyze.md) | How does `rcf-analyze` answer a question in an oracle repository? |
| [docs/bench.md](docs/bench.md) | How do the bench host, `rcf-bench` and remote radio checks work? |
| [docs/bench-agent.md](docs/bench-agent.md) | How do I set up the VM, and what are the VM agent's instructions? |
| [docs/labels.md](docs/labels.md) | What do the issue labels and their colours mean? |
| [docs/glossary.md](docs/glossary.md) | What does a word mean? |

## Install

Archon 0.20.x with the Claude provider, on macOS or Linux. Follow [Machine setup](docs/setup.md#machine-setup).

```sh
archon plugin add oe1ebg/radio-cps-factory@v1.0.0   # runs as oe1ebg/radio-cps-factory:rcf-deliver
python3 tools/rcf_release.py --dev                   # runs as rcf-deliver, from this checkout
```

Use one of the two, not both. `archon plugin add` reads public repositories only.

## Run

The commands show a linked pack. An installed pack runs as `oe1ebg/radio-cps-factory:<workflow>`.

```sh
archon workflow run --workflow rcf-deliver --project <project> --message "Describe the change"          # docs/deliver.md
archon workflow run --workflow rcf-bench --project <project> --message "What to capture or find out" # docs/bench.md
archon workflow run --workflow rcf-analyze --project <project> --message "The question"             # docs/analyze.md
```

- [Deliver a change](docs/deliver.md#start-a-run)
- [Run a bench batch](docs/bench.md#run-a-batch)
- [Analyse a question](docs/analyze.md#run)
- [Start a run from an issue label](docs/intake.md)

## Projects and profiles

A project holds `.archon/factory.json` and its `AGENTS.md`, nothing else of the factory. The file names a profile (`oracle`, `product`, `site`, `service` or `pack`) and holds the project's own values; this pack holds the profile, so a change to a shared rule is one pull request here. `oracle` and `product` run on the rcf workflows; the others run on the Archon Software Factory with the profile's policy documents. See [Profiles](docs/profiles.md).

## Maintain

```sh
python3 tools/rcf_release.py --dev      # once: link this checkout
```

- Run the checks in [AGENTS.md](AGENTS.md#before-you-commit) before each commit. `tools/ci.sh` runs them all.
- `tools/factory_bindings.py` binds the repositories that have a descriptor ([Bind repositories](docs/setup.md#bind-repositories)).
- This repository's own changes are built by the Archon Software Factory with the `pack` profile ([Profiles](docs/profiles.md)). The `factory` label, added by an account with write access, orders a change; the factory opens a pull request and merges only in its land stage, or through the merge queue step where `main` requires the merge queue ([AGENTS.md](AGENTS.md#git)).
- The folder layout is in [Layout](docs/architecture.md#layout).
- To update Archon or the pack, see [Update Archon or the pack](docs/setup.md#update-archon-or-the-pack).

## License

MIT, see [LICENSE](LICENSE).
