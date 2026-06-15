# Replicator for Firestore

> CDC replication for Firestore enabling cross-region failover in unsupported regions.

This repository provides a custom replicator for Firestore that is deployed as a cloud function, so you can have a fully synced read-replica in unsupported regions.

Read [SETUP](./SETUP.md) for the step-by-step guide to creating a fully-synced live replica.

## Why?

GCP limits native multi-region Firestore configurations to only the US and Europe regions (eur3, nam5, and nam7). For all other regions, you're restricted to point-in-time backups that take hours to restore, breaking the requirement of available backup replicas with zero data loss and near-zero downtime, which is oftentimes required for disaster recovery compliance.

## How?

```mermaid
flowchart LR
    subgraph "Source Region"
        DB1[(Primary DB)]
    end

    subgraph Replicator
        Eventarc --> PS[Pub/Sub] --> CF[Cloud Function]
    end

    subgraph "Target Region"
        DB2[(Replica DB)]
    end

    DB1 -->|written| Eventarc
    CF -->|forward txn| DB2
```

## Notes

This currently only implements uni-directional replication, so the replica database should be treated as read-only. Bi-directional sync can be useful if you are looking for load-distribution or geographical proximity to clients. We will have to handle things like infinite loops and transactional collisions to achieve it, [create an issue](https://github.com/PlumHQ/firestore-replicator/issues/new) if you're interested in exploring this.