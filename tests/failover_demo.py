import time
import uuid
import psycopg

DSN = "postgresql://root@localhost:26257/bank?sslmode=disable&connect_timeout=5"

ok = 0
failed_attempts = 0

print("Running... press Ctrl+C to stop")
while True:
    for attempt in range(1, 6):
        try:
            with psycopg.connect(DSN) as conn:
                node = conn.execute("SELECT crdb_internal.node_id()").fetchone()[0]
                conn.execute(
                    "INSERT INTO customers (full_name, email) VALUES (%s, %s)",
                    ("failover_test", f"{uuid.uuid4()}@test.com"),
                )
            ok += 1
            print(f"OK   | served by node {node} | total ok={ok} | failed attempts={failed_attempts}")
            break
        except psycopg.OperationalError as e:
            failed_attempts += 1
            print(f"RETRY| attempt {attempt} failed ({type(e).__name__}), trying again...")
            time.sleep(0.5)
    time.sleep(0.5)