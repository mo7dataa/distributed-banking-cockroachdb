# Demo: transfers, idempotency, concurrency and reconciliation.
# Run from the project root with the cluster up: python scripts/demo.py

import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

# this file lives in scripts/, the app package is one level up
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import retry as retry_module
from app.banking import apply_transfer
from app.database import get_connection


def create_account(name):
    # one customer and one account
    email = "demo-%s@example.com" % uuid.uuid4().hex

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO customers (full_name, email)
                VALUES (%s, %s)
                RETURNING customer_id
                """,
                (name, email)
            )
            customer_id = cur.fetchone()[0]

            cur.execute(
                """
                INSERT INTO accounts (customer_id)
                VALUES (%s)
                RETURNING account_id
                """,
                (customer_id,)
            )
            return cur.fetchone()[0]


def fund(account_id, amount):
    # test money: deposit plus its ledger row, so the books still reconcile
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE accounts
                SET balance = balance + %s
                WHERE account_id = %s
                RETURNING balance, currency
                """,
                (amount, account_id)
            )
            new_balance, currency = cur.fetchone()

            cur.execute(
                """
                INSERT INTO bank_transactions
                (
                    idempotency_key, tx_type,
                    destination_account_id,
                    amount, currency, status
                )
                VALUES (%s, 'DEPOSIT', %s, %s, %s, 'COMPLETED')
                RETURNING tx_id
                """,
                (uuid.uuid4(), account_id, amount, currency)
            )
            tx_id = cur.fetchone()[0]

            cur.execute(
                """
                INSERT INTO ledger_entries
                (tx_id, account_id, direction, amount, balance_after)
                VALUES (%s, %s, 'CREDIT', %s, %s)
                """,
                (tx_id, account_id, amount, new_balance)
            )


def balance(account_id):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT balance FROM accounts WHERE account_id = %s",
                (account_id,)
            )
            return cur.fetchone()[0]


def transfer(source, destination, amount, key):
    # None means the transfer gave up after its attempts, which is a reported
    # outcome here and not a broken run: the money still has to add up
    try:
        return apply_transfer(key, source, destination, Decimal(amount))
    except retry_module.RetryExhausted:
        return None


def rows_for_key(key):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM bank_transactions WHERE idempotency_key = %s",
                (key,)
            )
            return cur.fetchone()[0]


def reconciliation_rows():
    # accounts where the ledger does not add up to the balance
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    a.account_id,
                    a.balance,
                    coalesce(sum(
                        CASE WHEN l.direction = 'CREDIT'
                             THEN l.amount ELSE -l.amount END
                    ), 0) AS ledger_total
                FROM accounts a
                LEFT JOIN ledger_entries l
                    ON l.account_id = a.account_id
                GROUP BY a.account_id, a.balance
                HAVING a.balance <> coalesce(sum(
                    CASE WHEN l.direction = 'CREDIT'
                         THEN l.amount ELSE -l.amount END
                ), 0)
                """
            )
            return cur.fetchall()


def main():
    print("=== 1. two customers, two accounts, sender funded ===")
    sender = create_account("Demo Sender")
    receiver = create_account("Demo Receiver")
    fund(sender, Decimal("1000.00"))
    print("sender  ", sender, balance(sender))
    print("receiver", receiver, balance(receiver))

    print()
    print("=== 2. the same key sent twice ===")
    key = uuid.uuid4()
    first = transfer(sender, receiver, "200.00", key)
    second = transfer(sender, receiver, "200.00", key)
    print("first  :", first["tx_id"], "replayed", first["replayed"])
    print("second :", second["tx_id"], "replayed", second["replayed"])
    print("same transaction id:", first["tx_id"] == second["tx_id"])
    print("rows in bank_transactions for the key:", rows_for_key(key))
    print("sender  ", balance(sender))
    print("receiver", balance(receiver))

    print()
    print("=== 3. 20 concurrent transfers, one key ===")
    key = uuid.uuid4()

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(
            pool.map(
                lambda _: transfer(sender, receiver, "10.00", key),
                range(20)
            )
        )

    distinct = len({result["tx_id"] for result in results})
    rows = rows_for_key(key)

    print("transfers:", len(results))
    print("distinct transaction ids:", distinct)
    print("rows in bank_transactions for the key:", rows)
    print("sender  ", balance(sender))
    print("receiver", balance(receiver))

    print()
    print("=== 4. 50 concurrent transfers, 50 keys ===")
    sender_before = balance(sender)
    receiver_before = balance(receiver)
    keys = [uuid.uuid4() for _ in range(50)]

    started = time.time()

    with ThreadPoolExecutor(max_workers=25) as pool:
        results = list(
            pool.map(
                lambda key: transfer(sender, receiver, "1.00", key),
                keys
            )
        )

    duration = time.time() - started

    committed = [result for result in results if result is not None]
    moved = Decimal("1.00") * len(committed)

    sender_after = balance(sender)
    receiver_after = balance(receiver)

    print("50 transfers in %.2fs, committed %d" % (duration, len(committed)))
    print("sender  ", sender_before, "->", sender_after)
    print("receiver", receiver_before, "->", receiver_after)
    print("moved:", sender_before - sender_after, "(committed %s)" % moved)

    print()
    print("=== 5. reconciliation: ledger against accounts.balance ===")
    problems = reconciliation_rows()
    print("rows returned:", len(problems), "(must be 0)")

    print()
    print("=== 6. retry counters ===")
    counters = retry_module.stats.as_dict()
    print("transactions:", counters["transactions"])
    print("retries     :", counters["retries"])
    print("exhausted   :", counters["exhausted"])

    ok = (
        len(problems) == 0
        and distinct == 1
        and rows == 1
        and len(committed) > 0
        and sender_after == sender_before - moved
        and receiver_after == receiver_before + moved
    )

    print()
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
