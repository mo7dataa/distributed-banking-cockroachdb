# Distributed Banking System – CockroachDB Cluster

Course: Distributed Database Systems (Fall 2026). A simple banking transfer system on a
three-node CockroachDB cluster behind HAProxy: a Python command-line application,
idempotent transfers with a retry loop, and a stress test that measures the cluster under
load.

## Architecture

```
 application / tests
        |
   localhost:26257
        |
    [ HAProxy ]  --- health check: GET /health?ready=1 on port 8080
     /   |   \
 node1 node2 node3      (CockroachDB v23.1.0, insecure mode, 3 replicas per range)
```

| Service | Container | Host port |
|---|---|---|
| CockroachDB node 1 (Admin UI) | `cockroach-node1` | 8080 |
| CockroachDB node 2 | `cockroach-node2` | – |
| CockroachDB node 3 | `cockroach-node3` | – |
| HAProxy (SQL entry point) | `haproxy` | 26257 |
| HAProxy stats page | `haproxy` | 8404 |

Applications must connect **through HAProxy**, never to a single node:

```
postgresql://root@localhost:26257/bank?sslmode=disable
```

If the app itself runs inside the compose network, use `haproxy:26257` as the host. That
one connection string lives in `app/database.py`, so the CLI, the tests and the scripts
all go through HAProxy.

## Requirements

Docker Desktop for the three-node cluster, Python 3.10+, and:

```powershell
python -m pip install -r requirements.txt
```

That installs `psycopg[binary]` and `pytest`. Everything else the project uses is in the
Python standard library.

## What each member built

| Member | Part | Files | How to run its tests |
|---|---|---|---|
| 1 | Database design: schema, constraints, migrations, seed, integrity checks | `DATABASE_DESIGN.md`, `schema.sql`, `db/migrations/V001..V003`, `db/migrate.sh`, `db/seed/seed.sql`, `db/validation/validate.sql`, `db/tests/test_database.py`, `erd.png`, `erd_chen_bw.png` | `python db/tests/test_database.py` |
| 2 | Cluster, HAProxy, start/stop scripts, connection and failover checks | `docker-compose.yml`, `haproxy.cfg`, `start.ps1`, `stop.ps1`, `app/database.py`, `tests/test_connection.py`, `tests/test_failover.py`, `tests/failover_demo.py` | `python tests/test_connection.py`, `python tests/test_failover.py` |
| 3 | The command-line banking application | `app/banking.py` (customers, accounts, balance, transfer), `app/test_db.py`, `tests/test_banking_cli.py` | `python -m pytest tests/test_banking_cli.py -v` |
| 4 | Idempotent transfers and the retry loop | `app/retry.py`, the transfer part of `app/banking.py`, `tests/test_idempotency.py`, `scripts/demo.py` | `python -m pytest tests/test_idempotency.py -v` |
| 5 | Stress testing and observability | `scripts/stress_test.py` | `python scripts/stress_test.py --duration 60 --workers 20 --pairs 20` |

## Start / stop the cluster

```powershell
.\start.ps1     # docker compose up -d, then initializes the cluster (first run only)
.\stop.ps1      # docker compose down  (data stays in Docker volumes)
```

Never use `docker compose down -v` unless you want to delete all data.

Check the cluster: Admin UI http://localhost:8080 (3 live nodes) and HAProxy stats
http://localhost:8404 (3 servers UP).

## Create the schema (first run only)

From the project root (PowerShell):

```powershell
docker exec -i cockroach-node1 ./cockroach sql --insecure --host=haproxy:26257 -e "CREATE DATABASE IF NOT EXISTS bank"
Get-Content db\migrations\V001__create_tables_and_indexes.sql | docker exec -i cockroach-node1 ./cockroach sql --insecure --host=haproxy:26257
Get-Content db\migrations\V002__replication_zone_config.sql   | docker exec -i cockroach-node1 ./cockroach sql --insecure --host=haproxy:26257
Get-Content db\migrations\V003__presplit_scatter.sql          | docker exec -i cockroach-node1 ./cockroach sql --insecure --host=haproxy:26257
Get-Content db\seed\seed.sql                                  | docker exec -i cockroach-node1 ./cockroach sql --insecure --host=haproxy:26257
```

`db/migrate.sh` does the same thing in order and skips versions it has already applied.

## Run the application

```powershell
python -m app.banking
```

Use the `-m` form. `python app/banking.py` fails with `No module named 'app'`, because the
script's own folder goes on the import path instead of the project root. The tests and the
scripts import `app.banking` the same way, so run everything from the project root.

The menu:

```
1. Create Customer
2. Create Account
3. Get Account
4. Get Balance
5. Transfer Money
0. Exit
```

## Member 1 – database design

`DATABASE_DESIGN.md` is the written design: entities, ERD, normalisation, indexes,
constraints and the reasoning behind each choice. The schema has four tables:

- `customers` and `accounts`, with UUID primary keys so inserts spread over ranges instead
  of piling onto one hot key.
- `bank_transactions`, one row per business operation (`DEPOSIT`, `WITHDRAW`, `TRANSFER`),
  with a `UNIQUE` `idempotency_key` and a CHECK that a `TRANSFER` references two different
  accounts.
- `ledger_entries`, the append-only double-entry record. A transfer writes one `DEBIT` and
  one `CREDIT`; a deposit writes one `CREDIT`.

The schema also refuses an overdraft at the database level (`CHECK (balance >= 0)`), keeps
three replicas of every range, and pre-splits and scatters the three hot tables so a load
test uses all nodes from the first request.

Files: `DATABASE_DESIGN.md`, `schema.sql`, `db/migrations/V001` (tables, constraints,
indexes), `V002` (replication zones), `V003` (pre-split and scatter), `db/migrate.sh`,
`db/seed/seed.sql` (10 customers, 2 accounts each, 1000 and 5000 EGP, booked as real
deposits so the ledger reconciles), `db/validation/validate.sql`, `db/tests/test_database.py`.

`db/validation/validate.sql` holds the integrity queries: balance equals ledger net for
every account, no negative balances, and every transfer has its two ledger entries. Every
query in it must return zero rows.

```powershell
python db/tests/test_database.py     # constraints, rollback, validation queries
```

## Member 2 – cluster and connection layer

`docker-compose.yml` starts three CockroachDB v23.1.0 nodes plus HAProxy. `haproxy.cfg`
load-balances TCP connections to 26257 in round robin and health-checks each node with
`GET /health?ready=1` on port 8080, so a stopped node leaves the rotation on its own.
`start.ps1` brings the cluster up and initialises it on the first run, `stop.ps1` takes it
down without deleting data.

`app/database.py` holds the single connection string every other part uses.

Files: `docker-compose.yml`, `haproxy.cfg`, `start.ps1`, `stop.ps1`, `app/database.py`,
`tests/test_connection.py`, `tests/test_failover.py`, `tests/failover_demo.py`.

```powershell
python tests\test_connection.py   # connection, data present, 30 connections spread over all 3 nodes
python tests\test_failover.py     # stops a node while inserting, checks nothing is lost or duplicated
python tests\failover_demo.py     # live demo: prints which node serves each insert (Ctrl+C to stop)
```

`test_load_balancing` in `test_connection.py` needs three nodes: it opens 30 connections and
asserts that all three node ids show up. `test_failover.py` takes an optional container name
(default `cockroach-node2`) and cleans up the rows it creates.

## Member 3 – the command-line application

`app/banking.py` is the application: create a customer, create an account, read an account,
read a balance, transfer money. The transfer is the interesting one:

- the amount must be positive, at most two decimal places, and the two accounts must be
  different;
- both accounts must exist, be `ACTIVE` and use the same currency;
- the debit is conditional (`WHERE balance >= amount`), so the database itself refuses an
  overdraft and the code cannot talk it into one;
- the transaction row and the two ledger entries are written in the same transaction as the
  balance updates, so a failure leaves nothing behind.

Files: `app/banking.py` (the four read/write operations and the transfer),
`app/database.py` (connection), `app/test_db.py` (a one-line connection check),
`tests/test_banking_cli.py`.

```powershell
python -m pytest tests/test_banking_cli.py -v
```

The tests drive the real menu functions with `monkeypatch` on `builtins.input`, then check
the rows and the printed output. They need a running cluster with the schema applied.

## Member 4 – idempotency and the retry loop

Two files carry this part: `app/retry.py` and the transfer part of `app/banking.py`.

**Retry loop (`app/retry.py`).** `run_in_transaction(work)` runs `work(cur)` in one
transaction on a **new connection for every attempt**. An attempt is retried when:

- CockroachDB aborts the transaction with SQLSTATE `40001` (serialization failure) or
  `40003` (statement completion unknown);
- the connection dies (`psycopg.OperationalError`, and `InterfaceError` for a connection
  that is already closed), which is what a stopped node or a dropped socket looks like. The
  next attempt opens a fresh connection, so it lands on a healthy node through HAProxy and
  the user does not have to send the transfer again.

The wait between attempts is `BASE_DELAY * 2 ** (attempt - 1)` capped at `MAX_DELAY`, with
random jitter so clients that abort together do not retry together. After `MAX_ATTEMPTS`
(15) the loop raises `RetryExhausted`, which the CLI prints as `Transfer failed: Gave up
after 15 attempts: ...`, so a failure that is really permanent still ends with a clear
error instead of looping. Everything else (a rejected transfer, a unique violation) is
re-raised on the first attempt. The counters in `app.retry.stats` (transactions, retries,
exhausted) are what the stress test reports.

Retrying `40003` and retrying a lost connection are both safe for the same reason: the
client cannot tell whether the attempt committed. The transfer reserves its idempotency key
inside the transaction before any money moves, so if the lost attempt did commit, the retry
finds the key and reports the stored transfer instead of moving the money again.
`test_40003_after_the_commit_does_not_transfer_twice` proves exactly that case.

**Idempotency (`app/banking.py`).** `transfer_money()` creates one key per user operation
with `uuid4()` **before the retry loop** and passes it to
`apply_transfer(key, source, destination, amount)`, so every attempt sends the same key.
Inside the transaction, `transfer_once()`:

1. validates both accounts;
2. **reserves the key before any money moves**:
   `INSERT INTO bank_transactions (...) VALUES (..., 'PENDING')
   ON CONFLICT (idempotency_key) DO NOTHING RETURNING tx_id`. No row back means the
   operation already happened: the attempt stops, and `read_existing_transfer()` returns the
   stored row as the result (`This transfer was already recorded`) instead of failing or
   transferring again;
3. debits and credits, touching the two accounts **in account-number order** so two
   transfers in opposite directions lock the same rows in the same order instead of
   deadlocking;
4. writes the two ledger entries and flips the reserved row to `COMPLETED`.

All of it is one transaction. A failure anywhere, including the ledger insert, rolls back
the reservation and both balance updates, so nothing is half-applied and the key is not
burned. `bank_transactions.idempotency_key` is `UNIQUE`, so the database enforces the same
rule even if the application code has a bug.

`scripts/demo.py` shows the whole thing in six steps: two accounts, the same key sent twice,
20 concurrent transfers with one key, 50 concurrent transfers with 50 keys, the
reconciliation query, and the retry counters.

```powershell
python scripts\demo.py
```

### Member 4 tests

```powershell
python -m pytest tests/test_idempotency.py -v
```

| Test | Needs |
|---|---|
| `test_same_key_twenty_concurrent` | live cluster |
| `test_same_key_twice_creates_one_transfer` | live cluster |
| `test_hundred_concurrent_transfers_conserve_money` | live cluster |
| `test_opposite_transfers_at_the_same_time` | live cluster |
| `test_failure_after_the_debit_rolls_back` | live cluster |
| `test_40003_after_the_commit_does_not_transfer_twice` | live cluster |
| `test_transfer_while_a_node_is_stopped` | three-node Docker cluster, and `MEMBER4_NODE_DOWN=1` |
| `test_retryable_error_is_retried_and_succeeds` | no cluster |
| `test_lost_connection_is_retried` | no cluster |
| `test_permanent_connection_failure_ends_with_a_clear_error` | no cluster |
| `test_retry_loop_gives_up_with_a_clear_error` | no cluster |
| `test_non_retryable_error_is_not_retried` | no cluster |
| `test_one_key_per_operation` | no cluster |
| `test_every_attempt_uses_the_same_key` | no cluster |

One node is enough for the five cluster tests; only the node-down test needs the three-node
Docker cluster, because it runs `docker stop`. It is skipped unless `MEMBER4_NODE_DOWN=1`
is set:

```powershell
$env:MEMBER4_NODE_DOWN = "1"
python -m pytest tests/test_idempotency.py -k node_is_stopped -v
```

## Member 5 – stress testing and observability

`scripts/stress_test.py` puts the transfer path under load and reports what happened. It
calls the same `apply_transfer()` the CLI calls, from worker threads, and reads the retry
counters from `app.retry.stats`, so it needs no server and no HTTP endpoint. Customers and
accounts are created with plain SQL and each sender is funded with a real `DEPOSIT` plus its
ledger entry, so the books still reconcile afterwards.

What one run reports:

- successful throughput (successful transfers per second);
- latency minimum, mean, p50, p95, p99 and maximum;
- successful and failed transfers, the failure percentage, and an outcome breakdown
  (`OK`, `REPLAYED`, `REJECTED`, `RETRY_EXHAUSTED`, `DB_ERROR`, `ERROR`);
- retries and retry exhaustions during the run, from `app.retry.stats`;
- ledger reconciliation and negative balances over the accounts the run created;
- which node served fresh SQL connections through HAProxy
  (`SELECT crdb_internal.node_id()`, 30 samples);
- optionally, a node stopped and restarted in the middle of the run.

```powershell
python scripts\stress_test.py --duration 60 --workers 20 --pairs 20
```

| Flag | Meaning |
|---|---|
| `--duration` | load duration in seconds (default 60) |
| `--workers` | concurrent worker threads (default 20) |
| `--pairs` | dedicated sender/receiver account pairs (default 20) |
| `--amount` | amount per transfer in EGP (default 1.00) |
| `--output` | optional output filename prefix |
| `--fault-after` | stop a node this many seconds after the load starts |
| `--fault-node` | container to stop (default `cockroach-node2`) |
| `--fault-down-seconds` | how long the node stays down (default 15) |

Each run writes three files under `results/`: a JSON summary, a CSV with one row per
transfer, and a readable text summary. Paste the generated numbers into the report rather
than typing expected values.

How to read them: throughput is completed transfers per second; p50 is the median and p95
and p99 are the slow tail; a retry is not a failed transfer, it is a transaction CockroachDB
aborted and the loop ran again; a retry exhaustion is a transfer that gave up; ledger
mismatches and negative balances must both be zero. The node probe is routing evidence, not
CPU or memory: for those, capture the CockroachDB Admin UI (http://localhost:8080) and the
HAProxy stats page (http://localhost:8404) during the same run.

### Load while a node is down

```powershell
python scripts\stress_test.py --duration 90 --workers 20 --pairs 20 `
  --fault-after 20 --fault-node cockroach-node2 --fault-down-seconds 15
```

The script stops the container with Docker, keeps the load running, then starts it again,
and records both events in the summary. Do not stop more than one node: three replicas keep
quorum with one node down, and two would lose it. If Docker is not available the event is
recorded as an error and the ordinary load run still finishes.

This is the live version of `test_transfer_while_a_node_is_stopped` in
`tests/test_idempotency.py`: the same case (a transfer while a node is down), run once as a
single test and here as a full load run. A transfer that lands on the stopped node loses
its connection, the retry loop opens a fresh connection to a healthy node, and the transfer
completes, so the retries counter rises and the transfer count keeps climbing. Some
failures can still appear in the numbers: HAProxy needs a moment to drop the dead node, and
a connection that dies in the middle of a commit is reported as a failure by the client
even though the transfer may be recorded, which is why the idempotency key exists. A run
with `--fault-after` is not treated as failed because of those; the money still has to
reconcile.

## Run everything

```powershell
python db/tests/test_database.py          # Member 1
python tests\test_connection.py           # Member 2
python tests\test_failover.py             # Member 2 (stops a container)
python -m pytest tests/test_banking_cli.py -v     # Member 3
python -m pytest tests/test_idempotency.py -v     # Member 4
python scripts\demo.py                    # Member 4 demo
python scripts\stress_test.py --duration 60 --workers 20 --pairs 20   # Member 5
```

## Failure injection (for load tests)

```powershell
docker stop cockroach-node2      # take a node down
docker start cockroach-node2     # bring it back
```

With 3 replicas per range the cluster keeps quorum when one node is down, and HAProxy
removes the dead node from rotation after its health check fails. Do not stop two nodes at
once: quorum is lost and the database becomes unavailable.

Stopped nodes show as red on http://localhost:8404.

## Troubleshooting

- **HAProxy keeps restarting**: `docker logs --tail 5 haproxy`. `haproxy.cfg` must end with a
  newline and use LF line endings (enforced by `.gitattributes`).
- **Port 26257 already in use**: only HAProxy publishes 26257; node1 publishes only 8080.
- **`cockroach init` says already initialized**: harmless, the cluster is already set up.
- **`No module named 'app'`**: run from the project root and use `python -m app.banking` or
  `python -m pytest`. Bare `python app/banking.py` puts `app/` on the import path instead.
- **Tests cannot connect**: the tests use the connection string in `app/database.py`. Check
  that HAProxy is up (http://localhost:8404 shows three servers UP) and that the schema and
  the seed have been applied.
