"""
Stress test: throughput, latency and correctness under load.

Every worker calls the same transfer path the CLI uses, in its own thread, and
the retry counters come from app.retry.stats. The script creates its own
customers and accounts, so the seeded data is never touched.

Run from the project root with the cluster up:

  python scripts/stress_test.py --duration 60 --workers 20 --pairs 20
  python scripts/stress_test.py --duration 90 --workers 20 --pairs 20 ^
      --fault-after 20 --fault-node cockroach-node2 --fault-down-seconds 15
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import statistics
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import psycopg

# this file lives in scripts/, the app package is one level up
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import retry as retry_module
from app.banking import apply_transfer


DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://root@localhost:26257/bank?sslmode=disable",
)
OUTPUT_DIR = Path("results")
AMOUNT = "1.00"
FUNDING = "100000000.00"


def connect():
    return psycopg.connect(DATABASE_URL, connect_timeout=5)


def create_account(label):
    # one customer with one account, written straight to the database
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO customers (full_name, email)
                VALUES (%s, %s)
                RETURNING customer_id
                """,
                (
                    "Stress Test %s" % label,
                    "stress-%s-%s@example.com" % (label, uuid.uuid4().hex),
                ),
            )
            customer_id = cur.fetchone()[0]

            cur.execute(
                """
                INSERT INTO accounts (customer_id, currency)
                VALUES (%s, 'EGP')
                RETURNING account_id
                """,
                (customer_id,),
            )
            return cur.fetchone()[0]


def fund_account(account_id, amount=FUNDING):
    # test money, booked as a real DEPOSIT so the ledger still adds up
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE accounts
                SET balance = balance + %s
                WHERE account_id = %s
                RETURNING balance, currency
                """,
                (amount, account_id),
            )
            row = cur.fetchone()
            if row is None:
                raise RuntimeError("account not found: %s" % account_id)
            balance, currency = row

            cur.execute(
                """
                INSERT INTO bank_transactions
                    (idempotency_key, tx_type, destination_account_id,
                     amount, currency, status)
                VALUES (%s, 'DEPOSIT', %s, %s, %s, 'COMPLETED')
                RETURNING tx_id
                """,
                (uuid.uuid4(), account_id, amount, currency),
            )
            tx_id = cur.fetchone()[0]

            cur.execute(
                """
                INSERT INTO ledger_entries
                    (tx_id, account_id, direction, amount, balance_after)
                VALUES (%s, %s, 'CREDIT', %s, %s)
                """,
                (tx_id, account_id, amount, balance),
            )


def transfer(source, destination):
    # one transfer with its own key, the way the CLI sends one
    started = time.perf_counter()
    try:
        result = apply_transfer(
            uuid.uuid4(), source, destination, Decimal(AMOUNT)
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        return {
            "ok": True,
            "outcome": "REPLAYED" if result["replayed"] else "OK",
            "latency_ms": round(elapsed_ms, 3),
            "error": "",
        }
    except retry_module.RetryExhausted as error:
        outcome, message = "RETRY_EXHAUSTED", str(error)
    except ValueError as error:
        outcome, message = "REJECTED", str(error)
    except psycopg.Error as error:
        outcome, message = "DB_ERROR", str(error)
    except Exception as error:
        outcome, message = "ERROR", str(error)

    elapsed_ms = (time.perf_counter() - started) * 1000
    return {
        "ok": False,
        "outcome": outcome,
        "latency_ms": round(elapsed_ms, 3),
        "error": message[:300],
    }


def inject_node_failure(node, after_seconds, down_seconds,
                        stop_event, events, lock):
    # stop one node in the middle of the run, then bring it back
    if stop_event.wait(after_seconds):
        return

    try:
        subprocess.run(["docker", "stop", node], check=True,
                       capture_output=True, text=True)
        with lock:
            events.append({
                "event": "node_stopped",
                "node": node,
                "time": datetime.now(timezone.utc).isoformat(),
            })
    except Exception as error:
        with lock:
            events.append({"event": "node_stop_error", "node": node,
                           "error": str(error)})
        return

    time.sleep(down_seconds)

    try:
        subprocess.run(["docker", "start", node], check=True,
                       capture_output=True, text=True)
        with lock:
            events.append({
                "event": "node_restarted",
                "node": node,
                "time": datetime.now(timezone.utc).isoformat(),
            })
    except Exception as error:
        with lock:
            events.append({"event": "node_start_error", "node": node,
                           "error": str(error)})


def node_connection_distribution(samples=30):
    """Which node serves fresh SQL connections through HAProxy."""
    counts = Counter()
    errors = []

    for _ in range(samples):
        try:
            with connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT crdb_internal.node_id()")
                    counts[str(cur.fetchone()[0])] += 1
        except Exception as error:
            errors.append(str(error))

    return {"connections_per_node": dict(counts), "probe_errors": errors}


def reconcile_accounts(account_ids):
    if not account_ids:
        return {"mismatched_accounts": 0, "negative_balances": 0}

    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT count(*)
                FROM accounts a
                LEFT JOIN ledger_entries l ON l.account_id = a.account_id
                WHERE a.account_id = ANY(%s)
                GROUP BY a.account_id, a.balance
                HAVING a.balance <> COALESCE(SUM(
                    CASE WHEN l.direction = 'CREDIT' THEN l.amount ELSE -l.amount END
                ), 0)
                """,
                (account_ids,),
            )
            mismatched = cur.fetchall()

            cur.execute(
                """
                SELECT count(*)
                FROM accounts
                WHERE account_id = ANY(%s) AND balance < 0
                """,
                (account_ids,),
            )
            negative = cur.fetchone()[0]

    return {
        "mismatched_accounts": len(mismatched),
        "negative_balances": negative,
    }


def percentile(values, p):
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil((p / 100) * len(ordered)) - 1))
    return round(ordered[index], 3)


def main():
    global AMOUNT

    parser = argparse.ArgumentParser(description="banking transfer stress test")
    parser.add_argument("--duration", type=int, default=60,
                        help="load duration in seconds")
    parser.add_argument("--workers", type=int, default=20,
                        help="concurrent worker threads")
    parser.add_argument("--pairs", type=int, default=20,
                        help="dedicated sender/receiver account pairs")
    parser.add_argument("--fault-after", type=int, default=None,
                        help="stop a node this many seconds after the load starts")
    parser.add_argument("--fault-node", default="cockroach-node2",
                        help="container to stop for the fault test")
    parser.add_argument("--fault-down-seconds", type=int, default=15,
                        help="how long the node stays down")
    parser.add_argument("--amount", default=AMOUNT,
                        help="amount per transfer in EGP (default 1.00)")
    parser.add_argument("--output", default=None,
                        help="optional output filename prefix")
    args = parser.parse_args()

    if args.duration < 1 or args.workers < 1 or args.pairs < 1:
        parser.error("duration, workers and pairs must be positive")
    if args.fault_after is not None and args.fault_after >= args.duration:
        parser.error("--fault-after must be less than --duration")
    AMOUNT = args.amount

    print("[1/6] Checking the database...")
    retry_before = retry_module.stats.as_dict()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()

    print("[2/6] Creating %d dedicated account pairs..." % args.pairs)
    pairs = []
    account_ids = []
    for i in range(args.pairs):
        sender = create_account("sender-%d" % i)
        receiver = create_account("receiver-%d" % i)
        fund_account(sender)
        pairs.append((sender, receiver))
        account_ids.extend([sender, receiver])

    results = []
    result_lock = threading.Lock()
    fault_events = []
    fault_lock = threading.Lock()
    stop_fault = threading.Event()
    fault_thread = None

    if args.fault_after is not None:
        fault_thread = threading.Thread(
            target=inject_node_failure,
            args=(args.fault_node, args.fault_after, args.fault_down_seconds,
                  stop_fault, fault_events, fault_lock),
            daemon=True,
        )
        fault_thread.start()

    print("[3/6] Running %d workers for %ds..." % (args.workers, args.duration))
    start_wall = datetime.now(timezone.utc)
    start = time.perf_counter()
    deadline = start + args.duration

    def worker(worker_id):
        source, destination = pairs[worker_id % len(pairs)]
        local = []
        while time.perf_counter() < deadline:
            item = transfer(source, destination)
            item["worker"] = worker_id
            local.append(item)
        with result_lock:
            results.extend(local)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(worker, i) for i in range(args.workers)]
        for future in futures:
            future.result()

    elapsed = time.perf_counter() - start
    stop_fault.set()
    if fault_thread:
        fault_thread.join(timeout=args.fault_down_seconds + 20)

    print("[4/6] Collecting routing, retry and correctness metrics...")
    node_distribution = node_connection_distribution()
    retry_after = retry_module.stats.as_dict()
    reconciliation = reconcile_accounts(account_ids)

    successes = sum(1 for item in results if item["ok"])
    failures = len(results) - successes
    latencies = [item["latency_ms"] for item in results]
    outcome_counts = Counter(item["outcome"] for item in results)

    summary = {
        "project": "Distributed Banking System",
        "component": "transfer stress test",
        "started_at_utc": start_wall.isoformat(),
        "duration_seconds": round(elapsed, 3),
        "workers": args.workers,
        "account_pairs": args.pairs,
        "amount_per_transfer_egp": args.amount,
        "total_transfers_attempted": len(results),
        "successful_transfers": successes,
        "failed_transfers": failures,
        "failure_rate_percent": round((failures / len(results) * 100), 3) if results else 0,
        "throughput_successful_transfers_per_second": round(successes / elapsed, 3) if elapsed else 0,
        "latency_ms": {
            "min": round(min(latencies), 3) if latencies else None,
            "mean": round(statistics.mean(latencies), 3) if latencies else None,
            "p50": percentile(latencies, 50),
            "p95": percentile(latencies, 95),
            "p99": percentile(latencies, 99),
            "max": round(max(latencies), 3) if latencies else None,
        },
        "outcome_counts": dict(outcome_counts),
        "node_connection_distribution_probe": node_distribution,
        "retry_counters_before": retry_before,
        "retry_counters_after": retry_after,
        "retries_during_test": retry_after["retries"] - retry_before["retries"],
        "retry_exhaustions_during_test": retry_after["exhausted"] - retry_before["exhausted"],
        "ledger_reconciliation": reconciliation,
        "fault_injection_events": fault_events,
        "test_account_ids": [str(value) for value in account_ids],
        "notes": [
            "Transfers run in this process, so the retry counters are the ones from app.retry.stats for this run.",
            "Node distribution is sampled with fresh SQL connections through HAProxy; it is not CPU utilisation.",
            "For CPU, memory and leaseholder numbers, capture the CockroachDB Admin UI during the same run.",
            "Only accounts created by this script are used; seeded accounts are not modified.",
        ],
    }

    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = args.output or "stress_%s" % stamp
    json_path = OUTPUT_DIR / ("%s.json" % prefix)
    csv_path = OUTPUT_DIR / ("%s_transfers.csv" % prefix)
    report_path = OUTPUT_DIR / ("%s_summary.txt" % prefix)

    with json_path.open("w", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2)

    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["worker", "ok", "outcome", "latency_ms", "error"]
        )
        writer.writeheader()
        writer.writerows(results)

    with report_path.open("w", encoding="utf-8") as handle:
        handle.write("STRESS TEST SUMMARY\n")
        handle.write("=" * 36 + "\n")
        for key, value in summary.items():
            handle.write("%s: %s\n" % (key, json.dumps(value, ensure_ascii=False)))

    print("[5/6] Results")
    print("Transfers: %d | Success: %d | Failed: %d"
          % (len(results), successes, failures))
    print("Outcomes: %s" % dict(outcome_counts))
    print("Successful throughput: %s transfers/sec"
          % summary["throughput_successful_transfers_per_second"])
    print("Latency p50/p95/p99: %s / %s / %s ms"
          % (summary["latency_ms"]["p50"], summary["latency_ms"]["p95"],
             summary["latency_ms"]["p99"]))
    print("Retries: %d | Exhausted: %d"
          % (summary["retries_during_test"], summary["retry_exhaustions_during_test"]))
    print("Ledger mismatches: %d | Negative balances: %d"
          % (reconciliation["mismatched_accounts"],
             reconciliation["negative_balances"]))
    print("Node connection probe: %s"
          % node_distribution["connections_per_node"])

    print("[6/6] Saved:")
    print(json_path)
    print(csv_path)
    print(report_path)

    # The money has to add up in every run. Failed transfers only fail the run
    # when no outage was planned: during a planned outage some are expected.
    clean = (reconciliation["mismatched_accounts"] == 0
             and reconciliation["negative_balances"] == 0)
    if args.fault_after is None:
        clean = clean and failures == 0

    return 0 if clean else 1


if __name__ == "__main__":
    raise SystemExit(main())
