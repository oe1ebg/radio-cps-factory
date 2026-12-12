# Glossary

The words this pack uses, one meaning each, with a link to the section that defines it.
Read it when a word on another page is not clear.

**Contents**

[Automation identity](#automation-identity), [Bench](#bench), [Data folder](#data-folder), [Desk](#desk), [Gate](#gate), [Grade](#grade), [Job](#job), [Manifest](#manifest), [Oracle](#oracle), [Oracle repository](#oracle-repository), [Policy](#policy), [Product repository](#product-repository), [Publication](#publication), [Round](#round), [Run](#run), [Stack](#stack), [VM agent](#vm-agent)

## Automation identity

The signing identity that the gates commit with, separate from any human key. A signature proves which identity committed, not that anyone approved. See [setup](setup.md#machine-setup).

## Bench

The bench host: a Linux machine with the radios on USB and a Windows VM that runs the vendor software. Also short for the work done there. See [bench](bench.md).

## Data folder

The folder with an oracle repository's vendor material, outside the checkout. The policy names only the variable that holds its path. See [analyze](analyze.md#data-folder-layout).

## Desk

The oracle desk: the `rcf-oracle` child run that answers protocol questions from an oracle, and whose answers pass the leak filter. See [architecture](architecture.md#oracle-desk-and-confidentiality).

## Gate

A step in code that checks evidence and decides. Agents propose; gates decide. See [architecture](architecture.md#what-a-run-does).

## Grade

How sure a finding is: `C` (confirmed), `E` (evidence, not confirmed) or `?` (open). See [analyze](analyze.md#grading).

## Job

One folder in the jobs folder: the VM steps of an approved batch, signed by the gate, and the VM agent's results. See [bench](bench.md#jobs-folder-protocol).

## Manifest

In analysis, `manifest.json`: every file of the data folder with its sha256 and size. The plugin manifest is `archon-plugin.json`. See [analyze](analyze.md#nodes).

## Oracle

The reverse-engineered knowledge about a radio protocol that a product is built and checked against. See [architecture](architecture.md#several-oracles).

## Oracle repository

The repository that holds an oracle, where `rcf-bench` and `rcf-analyze` run. See [setup](oracle-repo-setup.md).

## Policy

The project's checks, paths and settings: its descriptor `.archon/factory.json` merged over its profile, or, until the project has moved, the file `.archon/radio-cps-factory.json`. See [policy](policy.md).

## Descriptor

The file `.archon/factory.json` of a project: its profile name and the values that differ from the profile. See [policy](policy.md#descriptor-and-profiles).

## Profile

The defaults of one kind of project, held in this pack under `profiles/`. See [profiles](profiles.md).

## Product repository

The repository of the radio programming software that `rcf-deliver` changes. See [setup](setup.md#product-repository-setup).

## Publication

What leaves the machine at the end of a run. In delivery, the policy key `publication` chooses: a push and a draft pull request (default), a push only, or nothing ([architecture](architecture.md#10-publish)). In analysis, the analyze key `publication` chooses: a local commit (default) or a draft pull request ([Publication](analyze.md#publication)).

## Round

One pass of the delivery loop: implement, checkpoint, QA, code review and verdict. See [architecture](architecture.md#7-rounds).

## Run

One execution of a workflow by Archon, with its own state and artifacts. See [deliver](deliver.md#follow-a-run).

## Stack

A chain of open `rcf-deliver` pull requests, each based on the one before it (policy `stack`). See [architecture](architecture.md#2-init).

## VM agent

A Claude Code session in the bench VM that operates the vendor software for jobs. See [bench-agent](bench-agent.md).

## See also

- [README](../README.md): the front page and docs index
- [How it works](architecture.md)
