# Database Design – Simple Banking Transfer System

**Course:** Distributed Database Systems (Fall 2026) · **Database:** CockroachDB v23.1
**Author:** Member 1 – Database Design

---

## 1. Overview

The system lets customers hold accounts and move money between them. The design has two goals:

1. **Correctness** – money is never created, lost, duplicated or overdrawn, even when requests are retried or a node fails.
2. **Distribution-friendliness** – data and writes spread evenly across all nodes, with no single hot range.

## 2. Entities and relationships

| Entity | Purpose |
|---|---|
| `customers` | A bank client. |
| `accounts` | A balance owned by one customer. |
| `bank_transactions` | One business operation: `DEPOSIT`, `WITHDRAW` or `TRANSFER`. |
| `ledger_entries` | Append-only double-entry record of every balance change. |

| Relationship | Cardinality | Meaning |
|---|---|---|
| `customers` → `accounts` | 1 : N | A customer owns many accounts. |
| `accounts` → `bank_transactions` (source) | 1 : N | An account can send many transactions. |
| `accounts` → `bank_transactions` (destination) | 1 : N | An account can receive many transactions. |
| `bank_transactions` → `ledger_entries` | 1 : N | A transfer produces 2 entries (debit + credit); a deposit/withdraw produces 1. |
| `accounts` → `ledger_entries` | 1 : N | Every balance change of an account is recorded. |

## 3. ERD

![ERD](erd.png)

The same diagram as Mermaid (renders directly on GitHub):

```mermaid
erDiagram
    customers ||--o{ accounts : owns
    accounts ||--o{ bank_transactions : "source"
    accounts ||--o{ bank_transactions : "destination"
    bank_transactions ||--|{ ledger_entries : produces
    accounts ||--o{ ledger_entries : "has entries"

    customers {
        UUID customer_id PK
        STRING email UK
        STRING full_name
        STRING phone
        TIMESTAMPTZ created_at
    }
    accounts {
        UUID account_id PK
        UUID customer_id FK
        STRING account_number UK
        STRING currency
        DECIMAL balance
        STRING status
        TIMESTAMPTZ created_at
        TIMESTAMPTZ updated_at
    }
    bank_transactions {
        UUID tx_id PK
        UUID idempotency_key UK
        STRING tx_type
        UUID source_account_id FK
        UUID destination_account_id FK
        DECIMAL amount
        STRING currency
        STRING status
        STRING failure_reason
        TIMESTAMPTZ created_at
    }
    ledger_entries {
        UUID entry_id PK
        UUID tx_id FK
        UUID account_id FK
        STRING direction
        DECIMAL amount
        DECIMAL balance_after
        TIMESTAMPTZ created_at
    }
```

## 4. Keys and constraints

| Table | Primary key | Foreign keys | Unique | Main CHECKs |
|---|---|---|---|---|
| `customers` | `customer_id` | – | `email` | non-empty name |
| `accounts` | `account_id` | `customer_id → customers` | `account_number` | `balance >= 0`; 3-char currency; status ∈ {ACTIVE, FROZEN, CLOSED} |
| `bank_transactions` | `tx_id` | `source_account_id`, `destination_account_id → accounts` | `idempotency_key` | `amount > 0`; type/status values; account columns must match the type (see below) |
| `ledger_entries` | `entry_id` | `tx_id → bank_transactions`, `account_id → accounts` | `(tx_id, account_id, direction)` | `amount > 0`; direction ∈ {DEBIT, CREDIT}; `balance_after >= 0` |

The type/account CHECK on `bank_transactions` guarantees data shape at the database level:
`DEPOSIT` has only a destination, `WITHDRAW` only a source, and `TRANSFER` has both, which must differ.

## 5. Design decisions and why

### 5.1 UUID primary keys (no hotspots)
CockroachDB stores data in key-ordered ranges. A sequential key (`SERIAL`, auto-increment) sends every new insert to the same range, hence the same node, creating a **hotspot**. All primary keys use `gen_random_uuid()`, so inserts are spread across all ranges and nodes. This is what lets the load test use every node evenly.

### 5.2 Indexes lead with the account, not the timestamp
A plain index on `created_at` has the same hotspot problem as a sequential key (all new rows land at the "end"). The statement indexes are `(account_id, created_at DESC)`, so writes spread across accounts, and "latest transactions of account X" is still one index scan.

| Index | Query it serves |
|---|---|
| `idx_accounts_customer (customer_id)` | List a customer's accounts. |
| `idx_bank_tx_source (source_account_id, created_at DESC) WHERE source_account_id IS NOT NULL` | Outgoing transactions of an account. **Partial**: DEPOSIT rows have a NULL source; indexing them would put all deposits in one index range (a hotspot). |
| `idx_bank_tx_destination (destination_account_id, created_at DESC) WHERE destination_account_id IS NOT NULL` | Incoming transactions of an account. Partial for the same reason (WITHDRAW rows have a NULL destination). |
| `idx_ledger_account_time (account_id, created_at DESC) STORING (direction, amount, balance_after)` | Account statement. `STORING` makes it a covering index, so no lookup back to the table (fewer cross-node reads). |
| `uq_bank_tx_idempotency` (unique) | Duplicate-request detection. |
| `uq_accounts_number`, `uq_customers_email` (unique) | Fast lookup by account number / email and uniqueness. |

Foreign-key columns are all covered by an index (explicit, or as the leading column of a composite index / the unique constraint `(tx_id, account_id, direction)`, which also serves "all entries of one transaction"). FK checks and deletes need this to avoid full scans. No redundant index is created, since every extra index slows down each insert.

### 5.3 Idempotency is built into the schema
`bank_transactions.idempotency_key` is a **client-generated UUID with a UNIQUE constraint**. If a client re-sends a request (timeout, retry, connection failover), the second `INSERT` violates the constraint instead of creating a second transfer. The application then returns the stored result. The database enforces this, so it holds even if two retries race on different nodes. (Retry/idempotency logic itself belongs to Member 4.)

### 5.4 Integrity enforced by the database
`CHECK (balance >= 0)` means an overdraft is impossible even if the application has a bug. Together with SERIALIZABLE isolation (CockroachDB's default), two concurrent withdrawals cannot both succeed against the same balance: one of them gets a retryable `40001` error.

### 5.5 Double-entry, append-only ledger
Every balance change writes immutable rows to `ledger_entries` with `balance_after`. This gives an audit trail and a reconciliation check: the sum of credits minus debits per account must equal `accounts.balance`. Appending is also write-friendly in a distributed system, since rows are never updated and so never contend.

### 5.6 Accepting one unavoidable hot spot
The `accounts.balance` row is updated by every transfer touching that account. A very popular account becomes a contended row, but this is inherent to the banking domain and is handled by keeping transactions short and retrying on `40001`. Contention is limited to the specific account rows involved, not the whole table.

### 5.7 Money and time types
`DECIMAL(18,2)` avoids floating-point rounding errors. `TIMESTAMPTZ` avoids time-zone ambiguity across nodes. Status/type columns are `STRING` with `CHECK` constraints rather than `ENUM` types to keep schema changes simple.

## 6. Replication and locality

- **Replication factor 3** is set on the `bank` database (`num_replicas = 3`). Each range is stored on 3 nodes and uses Raft consensus, so the cluster **survives the loss of any one node**. This is exactly what the "take down a node" stress test requires. It needs at least 3 nodes.
- **`gc.ttlseconds = 3600` on `accounts`**: this table has few rows but a very high update rate, creating many MVCC versions. A shorter GC window keeps its ranges small and reads fast. (A shorter TTL limits `AS OF SYSTEM TIME` history, which is acceptable here.)
- **Locality:** the project runs on a single-region cluster (Docker), so no multi-region configuration is needed. If nodes are started with `--locality=region=alex,zone=a|b|c`, the commented `constraints` block in `schema.sql` spreads one replica per zone.
- **Pre-split + scatter (section 6 of `schema.sql`):** UUID keys distribute evenly once there is enough data, but a new small table is a single range with one leaseholder, so a load test would hit only one node. The script splits `accounts`, `bank_transactions` and `ledger_entries` into 16 ranges each and scatters them, so all nodes serve traffic from the first request. Check with `SHOW RANGES FROM TABLE accounts;`.
- **Not used on purpose:** `REGIONAL BY ROW` / multi-region tables (not needed for one region, and they require extra licensing).

## 7. Notes for teammates

| For | Note |
|---|---|
| **Member 2** (cluster) | Run `schema.sql` once via the HAProxy address or any node. Keep ≥ 3 nodes so `num_replicas = 3` can be satisfied (with 2 nodes the "take down a node" test cannot succeed). Verify with `SHOW ZONE CONFIGURATION FROM DATABASE bank;`. |
| **Member 3** (backend) | A transfer must be **one SQL transaction**: update both account balances, insert 1 row in `bank_transactions` and 2 in `ledger_entries`, then `COMMIT`. To reduce deadlocks, always lock/update the account with the **smaller `account_id` first**. |
| **Member 4** (reliability) | Generate `idempotency_key` on the client **once per logical request** and reuse it on every retry. Treat a unique-violation on `uq_bank_tx_idempotency` as "already processed". Retry on SQLSTATE `40001`. |
| **Member 5** (testing) | Reconciliation check after load/failure tests: `SELECT a.account_id, a.balance, COALESCE(l.net, 0) AS ledger_net FROM accounts a LEFT JOIN (SELECT account_id, SUM(CASE direction WHEN 'CREDIT' THEN amount ELSE -amount END) AS net FROM ledger_entries GROUP BY account_id) l USING (account_id) WHERE a.balance <> COALESCE(l.net, 0);` should return no rows (opening balances must also be written as DEPOSIT + ledger entry, as in the sample data; `LEFT JOIN` also catches accounts with no ledger entries). Use `SHOW RANGES FROM TABLE accounts;` to show data/leaseholders spread across nodes. |

## 8. Assumptions

- One currency per transaction; both accounts of a transfer share the same currency (checked in the application layer).
- Closed or frozen accounts must not take part in transactions (checked in the application layer using `accounts.status`).
- Authentication, fees and interest are out of scope for this simple system.

## 9. Deliverables of Member 1 (per the Final Track Distribution)

| Task | Where |
|---|---|
| ERD and database schema design | `erd.png`, sections 2-6 of this file |
| SQL migrations | `db/migrations/V001..V003` + `db/migrate.sh` (versioned, applied once each, tracked in `bank.schema_migrations`); `schema.sql` is the same schema in one file |
| Accounts, Transfers, Transfer Requests | `accounts` = accounts; `bank_transactions` = transfers (also deposits/withdrawals); **transfer requests** = the client `idempotency_key` stored (UNIQUE) on each `bank_transactions` row, so a retried request can never create a second transfer |
| PK / FK / constraints | section 4 |
| Seed data and validation queries | `db/seed/seed.sql` (10 customers, 20 accounts, opening balances as DEPOSIT + ledger entry); `db/validation/validate.sql` (8 checks, all return **zero rows** when healthy) |
| Test constraints and rollback | `db/tests/test_database.py`: 15 constraint-rejection tests, insufficient-balance test, half-way-failure rollback test, valid transfer, idempotency, plus all validation checks |

How to run (after the 3-node cluster is up, via HAProxy):

```bash
COCKROACH_HOST=localhost:26257 ./db/migrate.sh
cockroach sql --insecure --host=localhost:26257 -f db/seed/seed.sql
pip install "psycopg[binary]"
DATABASE_URL="postgresql://root@localhost:26257/bank?sslmode=disable" python db/tests/test_database.py
```
