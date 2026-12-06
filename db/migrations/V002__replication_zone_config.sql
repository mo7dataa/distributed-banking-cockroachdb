-- V002 - replication (3 replicas) and GC settings
-- Part of the 'bank' schema (CockroachDB v23.1). Idempotent.

SET database = bank;

-- -----------------------------------------------------------------------------
-- 5) Replication / locality (zone configuration)
--    Keep 3 replicas of every range so the cluster survives the loss of any ONE
--    node (needed for the "take down a node" stress test). Requires >= 3 nodes.
-- -----------------------------------------------------------------------------
ALTER DATABASE bank CONFIGURE ZONE USING
    num_replicas = 3,
    gc.ttlseconds = 14400;          -- 4 h of MVCC history (CockroachDB default)

-- `accounts` is updated on every transaction -> many MVCC versions of few rows.
-- A shorter GC window keeps those ranges small and reads fast.
ALTER TABLE accounts CONFIGURE ZONE USING
    num_replicas = 3,
    gc.ttlseconds = 3600;

-- Optional (only if Member 2 starts nodes with --locality, e.g.
-- --locality=region=alex,zone=a|b|c): spread replicas one per zone.
-- ALTER DATABASE bank CONFIGURE ZONE USING
--     num_replicas = 3,
--     constraints = '{"+zone=a": 1, "+zone=b": 1, "+zone=c": 1}';

