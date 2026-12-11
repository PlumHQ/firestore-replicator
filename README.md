# Replicator for Firestore

> CDC replication for Firestore enabling cross-region failover in unsupported multi-region locations.

This repository provides a custom replicator for Firestore that is deployed as a cloud function, so you can have a fully synced read-replica in regions not covered under multi-region locations.

Read [SETUP](./SETUP.md) for the step-by-step guide to creating a fully-synced live replica.

## Why?

GCP limits native multi-region Firestore configurations to only the US and Europe regions (eur3, nam5, and nam7). For all other regions, you're restricted to point-in-time backups that take hours to restore, breaking the requirement of available backup replicas with zero data loss and near-zero downtime, which is oftentimes required for disaster recovery compliance.

## How?

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./assets/replication-pipeline-dark.svg">
  <img alt="Replication pipeline: writes to the primary database in the source region flow through Eventarc and Pub/Sub to a Cloud Function, which forwards each transaction to the replica database in the target region. Rejected writes are retried and events that can't be processed go to a dead-letter queue that raises an alert." src="./assets/replication-pipeline-light.svg">
</picture>

## Notes

This currently only implements uni-directional replication, so the replica database should be treated as read-only. Bi-directional sync can be useful if you are looking for load-distribution or geographical proximity to clients. We will have to handle things like infinite loops and transactional collisions to achieve it, [create an issue](https://github.com/PlumHQ/firestore-replicator/issues/new) if you're interested in exploring this.

You can still implement a simple proxy for distributing read-only operations to the replica, but you would have to make sure the replica is strictly treated as read-only. It is highly advised to enforce it via IAM deny policies (`datastore.entities.*`) and security rules to block write operations.