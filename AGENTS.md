# Firestore Replication Toolkit

This repository provides resources for setting up live Firestore replication to implement multi-region capabilities.

## Usage

The primary goal of this repository is to help you set up a live-synced Firestore replica in another GCP region.

To do this, you simply need to follow the steps in `SETUP.md`.

**IMPORTANT**: All commands you will run following the setup guide touch and provision real infrastructure on the user's GCP project. Make sure you are aligned on the user's intentions and project specific details like project ID and region, before jumping to the setup.

## Prerequisites

- The `SETUP.md` guide assumes `python3` for the binary name. You should be using the python binary available on your path.
- Install the required dependencies mentioned in the root `requirements.txt`. Don't confuse the python versions and dependencies defined in the `replicator` folder, they are only used to setup the cloud function environment.

## Development

If you are aiming to hack, contribute, or play around with this repository, here is a quick development guide that shows you around:

- `README.md`: This contains the intention and architecture of the project.
- `SETUP.md`: This contains the setup guide for setting up a replica.
- `replicator`: This folder contains the main replicator source code that runs as a cloud function.
- `scripts`: This contains various helper scripts referenced by the `SETUP.md` guide for simplifying various deployment tasks.
- `test`: This contains e2e test files and validation scripts.
  **IMPORTANT**: These are not unit tests, they touch real infra to test live behavior.