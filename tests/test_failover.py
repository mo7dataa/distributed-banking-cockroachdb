"""Automated failover test: a node is stopped while inserts keep running.

Run (from the project root, cluster must be up and migrations applied):
    python tests/test_failover.py                 # stops cockroach-node2
    python tests/test_failover.py cockroach-node3 # stop another node

What it does:
  1. Starts a worker that keeps inserting customers through HAProxy (localhost:26257).
  2. After 5 s it stops one CockroachDB node (docker stop).
  3. After 20 s it starts the node again, then lets the worker run a bit longer.
  4. Verifies that EVERY logical insert eventually succeeded and exactly one row
     exists for each (no loss, no duplicates), then cleans up its test rows.

Exit code 0 = PASS, 1 = FAIL.
"""
import subprocess
import sys
import threading
import time
import uuid

import psycopg

DSN = "postgresql://root@localhost:26257/bank?sslmode=disable&connect_timeout=5"
NODE = sys.argv[1] if len(sys.argv) > 1 else "cockroach-node2"
TAG = f"failover-{uuid.uuid4().hex[:8]}"
MAX_ATTEMPTS = 10

stop_event = threading.Event()
stats = {"done": 0, "retries": 0, "gave_up": 0}


def insert_one(i):
    """Insert one customer. The email is fixed per logical insert, so a retry
    after a dropped connection can never create a duplicate (idempotent)."""
    email = f"{TAG}-{i}@test.com"
    for _ in range(MAX_ATTEMPTS):
        try:
            with psycopg.connect(DSN) as conn:
                conn.execute(
                    "INSERT INTO customers (full_name, email) VALUES (%s, %s) "
                    "ON CONFLICT (email) DO NOTHING",
                    (TAG, email),
                )
            return True
        except psycopg.OperationalError:
            stats["retries"] += 1
            time.sleep(0.5)
    return False


def worker():
    i = 0
    while not stop_event.is_set():
        if insert_one(i):
            stats["done"] += 1
        else:
            stats["gave_up"] += 1
        i += 1
        time.sleep(0.2)
    stats["total"] = i


def docker(action):
    print(f"[test] docker {action} {NODE}")
    subprocess.run(["docker", action, NODE], check=True, stdout=subprocess.DEVNULL)


def main():
    t = threading.Thread(target=worker)
    t.start()
    try:
        time.sleep(5)
        docker("stop")
        time.sleep(15)
        docker("start")
        time.sleep(15)
    finally:
        stop_event.set()
        t.join()

    with psycopg.connect(DSN) as conn:
        rows = conn.execute(
            "SELECT count(*) FROM customers WHERE full_name = %s", (TAG,)
        ).fetchone()[0]
        conn.execute("DELETE FROM customers WHERE full_name = %s", (TAG,))

    total = stats["total"]
    print(f"[test] logical inserts: {total}, succeeded: {stats['done']}, "
          f"gave up: {stats['gave_up']}, connection retries: {stats['retries']}, "
          f"rows in DB: {rows}")

    ok = stats["gave_up"] == 0 and rows == total
    print("PASS: no insert lost or duplicated while a node was down" if ok
          else "FAIL: inserts were lost or duplicated")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
