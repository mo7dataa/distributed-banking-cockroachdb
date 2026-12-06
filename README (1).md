# Distributed Banking System – CockroachDB Cluster

Course: Distributed Database Systems (Fall 2026). This repo holds the database design
(Member 1) and the cluster / connection layer (Member 2).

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

If the app itself runs inside the compose network, use `haproxy:26257` as the host.

## Requirements

Docker Desktop, Python 3.10+ and `pip install "psycopg[binary]"`.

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

See `DATABASE_DESIGN.md` for the schema, ERD and constraints.

## Automated tests

```powershell
python tests\test_connection.py   # connection, data present, load balancing across 3 nodes
python tests\test_failover.py     # stops a node while inserting, checks nothing is lost/duplicated
python tests\failover_demo.py     # live demo: prints which node serves each insert (Ctrl+C to stop)
```

`test_failover.py` takes an optional container name (default `cockroach-node2`).
It cleans up the rows it creates.

## Failure injection (for load tests)

```powershell
docker stop cockroach-node2      # take a node down
docker start cockroach-node2     # bring it back
```

With 3 replicas per range the cluster keeps quorum when one node is down, and HAProxy
removes the dead node from rotation after its health check fails. Do not stop two nodes
at once: quorum is lost and the database becomes unavailable.

Stopped nodes show as red on http://localhost:8404.

## Troubleshooting

- **HAProxy keeps restarting**: `docker logs --tail 5 haproxy`. `haproxy.cfg` must end with a
  newline and use LF line endings (enforced by `.gitattributes`).
- **Port 26257 already in use**: only HAProxy publishes 26257; node1 publishes only 8080.
- **`cockroach init` says already initialized**: harmless, the cluster is already set up.
