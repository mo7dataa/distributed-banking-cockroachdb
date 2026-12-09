# Idempotency and retry tests.
#
# Each docstring says whether the test needs a live cluster.
# Run from the project root:  python -m pytest tests/test_idempotency.py -v

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest

from app import banking
from app import retry as retry_module
from app.banking import apply_transfer, transfer_money
from app.database import get_connection


NODE = os.environ.get("MEMBER4_FAILOVER_NODE", "cockroach-node2")
#############################################################################


def create_accounts(sender_balance=Decimal("1000.00")):
    # two fresh accounts: sender funded, receiver empty
    account_ids = []

    with get_connection() as conn:
        with conn.cursor() as cur:
            for name in ["Sender", "Receiver"]:
                email = f"idem-{name.lower()}-{uuid4().hex}@example.com"

                cur.execute("""
                    INSERT INTO customers (full_name, email)
                    VALUES (%s, %s)
                    RETURNING customer_id
                """, (name, email))

                customer_id = cur.fetchone()[0]

                cur.execute("""
                    INSERT INTO accounts (customer_id)
                    VALUES (%s)
                    RETURNING account_id
                """, (customer_id,))

                account_ids.append(cur.fetchone()[0])

    sender, receiver = account_ids

    if sender_balance > 0:
        deposit(sender, sender_balance)

    return sender, receiver


def deposit(account_id, amount):
    # opening balance, booked as a DEPOSIT with its ledger entry so the
    # reconciliation query stays clean
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE accounts
                SET balance = balance + %s
                WHERE account_id = %s
                RETURNING balance
            """, (amount, account_id))

            new_balance = cur.fetchone()[0]

            cur.execute("""
                INSERT INTO bank_transactions
                (idempotency_key, tx_type,
                 destination_account_id, amount, status)
                VALUES (%s, 'DEPOSIT', %s, %s, 'COMPLETED')
                RETURNING tx_id
            """, (uuid4(), account_id, amount))

            tx_id = cur.fetchone()[0]

            cur.execute("""
                INSERT INTO ledger_entries
                (tx_id, account_id, direction, amount, balance_after)
                VALUES (%s, %s, 'CREDIT', %s, %s)
            """, (tx_id, account_id, amount, new_balance))


def transactions_for_key(key):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT tx_id, amount, status
                FROM bank_transactions
                WHERE idempotency_key = %s
            """, (key,))

            return cur.fetchall()


def ledger_counts(tx_id):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT direction, count(*)
                FROM ledger_entries
                WHERE tx_id = %s
                GROUP BY direction
            """, (tx_id,))

            return dict(cur.fetchall())


def balance_of(account_id):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT balance
                FROM accounts
                WHERE account_id = %s
            """, (account_id,))

            return cur.fetchone()[0]


def run_transfer(key, source, destination, amount):
    # one client operation, the way the CLI runs it
    return apply_transfer(key, source, destination, Decimal(amount))
#############################################################################


def test_same_key_twenty_concurrent():
    """Needs a live cluster.

    20 requests with the same key fired at the same instant: one inserts the
    transaction row, the other 19 hit the reservation and get the stored row
    back. Exactly one transaction row, exactly one pair of ledger entries, the
    money moved once, and every request gets the same answer.
    """
    sender, receiver = create_accounts()

    key = uuid4()
    barrier = Barrier(20)

    def send(_):
        barrier.wait()
        return run_transfer(key, sender, receiver, "200.00")

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(send, range(20)))

    # one inserted the transfer, the other 19 replayed it
    assert sorted(result["replayed"] for result in results) == [False] + [True] * 19

    # every request gets the same answer
    answers = [
        {field: value for field, value in result.items() if field != "replayed"}
        for result in results
    ]
    assert all(answer == answers[0] for answer in answers)

    rows = transactions_for_key(key)
    assert len(rows) == 1
    assert rows[0][2] == "COMPLETED"
    assert ledger_counts(rows[0][0]) == {"DEBIT": 1, "CREDIT": 1}

    assert balance_of(sender) == Decimal("800.00")
    assert balance_of(receiver) == Decimal("200.00")


def test_same_key_twice_creates_one_transfer(monkeypatch, capsys):
    """Needs a live cluster.

    Two CLI runs send the same idempotency key, which is what a client does
    when it re-sends a request it is not sure about. The second run reports
    the stored transfer instead of moving the money again.
    """
    sender, receiver = create_accounts()

    # transfer_money() makes the key itself, so pin it to send the same one twice
    key = uuid4()
    monkeypatch.setattr(banking, "uuid4", lambda: key)

    inputs = iter([str(sender), str(receiver), "200"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))
    transfer_money()
    first_output = capsys.readouterr().out

    inputs = iter([str(sender), str(receiver), "200"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))
    transfer_money()
    second_output = capsys.readouterr().out

    rows = transactions_for_key(key)

    assert "Transfer completed successfully!" in first_output
    assert "already recorded" in second_output

    # both runs report the same transaction
    assert str(rows[0][0]) in first_output
    assert str(rows[0][0]) in second_output

    assert len(rows) == 1
    assert rows[0][2] == "COMPLETED"
    assert ledger_counts(rows[0][0]) == {"DEBIT": 1, "CREDIT": 1}

    assert balance_of(sender) == Decimal("800.00")
    assert balance_of(receiver) == Decimal("200.00")


def test_hundred_concurrent_transfers_conserve_money():
    """Needs a live cluster.

    100 transfers of 5.00 with 100 different keys run 40 at a time against one
    sender account. The final balance is the opening balance minus what
    succeeded, the two accounts still add up to the opening balance, and no
    balance ever went negative.

    Not every transfer has to win: 40 writers on one row means CockroachDB
    aborts all but one of them per round, so a few can use up their attempts
    and give up. The money is what has to stay correct.
    """
    sender, receiver = create_accounts()

    keys = [uuid4() for _ in range(100)]

    def send(key):
        try:
            return run_transfer(key, sender, receiver, "5.00")
        except retry_module.RetryExhausted:
            return None

    with ThreadPoolExecutor(max_workers=40) as pool:
        results = list(pool.map(send, keys))

    succeeded = [result for result in results if result is not None]
    moved = Decimal("5.00") * len(succeeded)

    print("committed %d of %d transfers" % (len(succeeded), len(keys)))
    assert succeeded, "no transfer got through, the retry loop is not working"

    sender_balance = balance_of(sender)
    receiver_balance = balance_of(receiver)

    assert sender_balance == Decimal("1000.00") - moved
    assert receiver_balance == moved
    assert sender_balance + receiver_balance == Decimal("1000.00")
    assert sender_balance >= 0

    # one transaction row and two ledger entries for every transfer that
    # committed, and nothing for the ones that gave up
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT count(*)
                FROM bank_transactions
                WHERE source_account_id = %s AND destination_account_id = %s
            """, (sender, receiver))
            assert cur.fetchone()[0] == len(succeeded)

            cur.execute("""
                SELECT count(*)
                FROM ledger_entries l
                JOIN bank_transactions t ON t.tx_id = l.tx_id
                WHERE t.source_account_id = %s
                  AND t.destination_account_id = %s
            """, (sender, receiver))
            assert cur.fetchone()[0] == 2 * len(succeeded)


def test_opposite_transfers_at_the_same_time():
    """Needs a live cluster.

    A sends to B while B sends to A. The two attempts touch the same two rows
    in the same account-number order, so the conflict is a retryable 40001 and
    not a deadlock: both transfers succeed and both balances end unchanged.
    """
    first, second = create_accounts(sender_balance=Decimal("500.00"))

    # the receiver needs its own 500.00 to send back
    deposit(second, Decimal("500.00"))

    barrier = Barrier(2)

    def send(source, destination):
        barrier.wait()
        return run_transfer(uuid4(), source, destination, "100.00")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(send, first, second),
            pool.submit(send, second, first)
        ]
        results = [future.result() for future in futures]

    assert len(results) == 2
    assert all(result["replayed"] is False for result in results)

    # both transfers landed, so both accounts are back where they started
    assert balance_of(first) == Decimal("500.00")
    assert balance_of(second) == Decimal("500.00")


class FailingCursor:
    # a real cursor that dies on the ledger insert, to force a failure after
    # the debit has already run in the same transaction
    def __init__(self, cur):
        self.cur = cur

    def execute(self, sql, params=None):
        if "INSERT INTO ledger_entries" in sql:
            raise psycopg.errors.RaiseException("simulated failure after the debit")

        return self.cur.execute(sql, params)

    def fetchone(self):
        return self.cur.fetchone()

    def fetchall(self):
        return self.cur.fetchall()


def test_failure_after_the_debit_rolls_back():
    """Needs a live cluster.

    The transfer fails after the debit and the credit have run, at the ledger
    insert. The whole transaction rolls back: the balance is unchanged, no
    transaction row exists for the key, and the receiver is untouched.
    """
    sender, receiver = create_accounts()

    key = uuid4()

    def work(cur):
        return banking.transfer_once(
            FailingCursor(cur), key, sender, receiver, Decimal("200.00")
        )

    with pytest.raises(psycopg.errors.RaiseException):
        retry_module.run_in_transaction(work)

    assert transactions_for_key(key) == []
    assert balance_of(sender) == Decimal("1000.00")
    assert balance_of(receiver) == Decimal("0.00")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT count(*)
                FROM ledger_entries
                WHERE account_id IN (%s, %s)
            """, (sender, receiver))

            # only the opening deposit is left
            assert cur.fetchone()[0] == 1


class CommitThenLoseTheAck:
    def __init__(self, conn, state):
        self.conn = conn
        self.state = state

    def __enter__(self):
        return self.conn.__enter__()

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is not None:
            return self.conn.__exit__(exc_type, exc_value, traceback)

        self.conn.commit()
        self.conn.close()

        if not self.state["lost"]:
            self.state["lost"] = True
            raise psycopg.errors.StatementCompletionUnknown(
                "the commit landed, the acknowledgement did not"
            )

        return False


def test_40003_after_the_commit_does_not_transfer_twice(monkeypatch):
    """Needs a live cluster.

    The attempt commits and then loses the acknowledgement, so the client sees
    40003 and cannot know whether the money moved. The retry sends the same key,
    finds it already reserved, and reports the stored transfer: one transaction
    row, one DEBIT and one CREDIT, and the money moved once.
    """
    sender, receiver = create_accounts()

    key = uuid4()
    state = {"lost": False, "connections": 0}
    real_get_connection = retry_module.get_connection

    def lose_the_first_ack():
        state["connections"] += 1
        conn = real_get_connection()
        if state["connections"] == 1:
            return CommitThenLoseTheAck(conn, state)
        return conn

    monkeypatch.setattr(retry_module, "get_connection", lose_the_first_ack)

    retries_before = retry_module.stats.as_dict()["retries"]
    result = run_transfer(key, sender, receiver, "200.00")
    retries_after = retry_module.stats.as_dict()["retries"]

    assert state["lost"] is True
    assert retries_after == retries_before + 1

    assert result["replayed"] is True

    rows = transactions_for_key(key)
    assert len(rows) == 1
    assert rows[0][2] == "COMPLETED"
    assert str(rows[0][0]) == str(result["tx_id"])
    assert ledger_counts(rows[0][0]) == {"DEBIT": 1, "CREDIT": 1}

    assert balance_of(sender) == Decimal("800.00")
    assert balance_of(receiver) == Decimal("200.00")


@pytest.mark.skipif(
    os.environ.get("MEMBER4_NODE_DOWN") != "1",
    reason="needs the 3-node Docker cluster and docker stop; "
           "set MEMBER4_NODE_DOWN=1 to run it"
)
def test_transfer_while_a_node_is_stopped():
    """Needs the 3-node Docker cluster: it stops a node with docker stop.

    One node is stopped, then one transfer is sent, once. The cluster keeps
    quorum with the other two nodes. If the attempt lands on the stopped node
    the connection dies, the retry opens a fresh connection to a healthy node,
    and the transfer completes without the client sending anything again: one
    transaction row, one pair of ledger entries, the money moved once.
    """
    sender, receiver = create_accounts()

    key = uuid4()

    subprocess.run(["docker", "stop", NODE], check=True, stdout=subprocess.DEVNULL)

    try:
        result = run_transfer(key, sender, receiver, "200.00")
    finally:
        subprocess.run(
            ["docker", "start", NODE], check=True, stdout=subprocess.DEVNULL
        )

    assert result["replayed"] is False

    rows = transactions_for_key(key)
    assert len(rows) == 1
    assert ledger_counts(rows[0][0]) == {"DEBIT": 1, "CREDIT": 1}

    assert balance_of(sender) == Decimal("800.00")
    assert balance_of(receiver) == Decimal("200.00")


def test_retryable_error_is_retried_and_succeeds(monkeypatch):
    """No cluster needed: the connection is replaced by a fake.

    A 40001 and a 40003 are both retried, and the third attempt returns its
    result.
    """
    monkeypatch.setattr(retry_module, "get_connection", FakeConnection)
    monkeypatch.setattr(retry_module, "BASE_DELAY", 0.001)

    attempts = {"count": 0}

    def work(cur):
        attempts["count"] += 1

        if attempts["count"] == 1:
            raise psycopg.errors.SerializationFailure("simulated 40001")

        if attempts["count"] == 2:
            raise psycopg.errors.StatementCompletionUnknown("simulated 40003")

        return "done"

    retries_before = retry_module.stats.as_dict()["retries"]

    assert retry_module.run_in_transaction(work) == "done"
    assert attempts["count"] == 3
    assert retry_module.stats.as_dict()["retries"] == retries_before + 2


def test_retry_loop_gives_up_with_a_clear_error(monkeypatch):
    """No cluster needed: the connection is replaced by a fake.

    After the last allowed attempt the loop stops and raises RetryExhausted
    with the attempt count and the last error.
    """
    monkeypatch.setattr(retry_module, "get_connection", FakeConnection)
    monkeypatch.setattr(retry_module, "MAX_ATTEMPTS", 3)
    monkeypatch.setattr(retry_module, "BASE_DELAY", 0.001)

    attempts = {"count": 0}

    def work(cur):
        attempts["count"] += 1
        raise psycopg.errors.SerializationFailure("always conflicting")

    with pytest.raises(retry_module.RetryExhausted) as caught:
        retry_module.run_in_transaction(work)

    assert attempts["count"] == 3
    assert caught.value.attempts == 3
    assert "Gave up after 3 attempts" in str(caught.value)


def test_non_retryable_error_is_not_retried(monkeypatch):
    """No cluster needed: the connection is replaced by a fake.

    A unique violation is not a conflict, so it reaches the caller on the
    first attempt.
    """
    monkeypatch.setattr(retry_module, "get_connection", FakeConnection)

    attempts = {"count": 0}

    def work(cur):
        attempts["count"] += 1
        raise psycopg.errors.UniqueViolation("duplicate key")

    with pytest.raises(psycopg.errors.UniqueViolation):
        retry_module.run_in_transaction(work)

    assert attempts["count"] == 1


def test_lost_connection_is_retried(monkeypatch):
    """No cluster needed: the connection is replaced by a fake.

    A dropped connection and an already closed connection are both retried, and
    the third attempt returns its result.
    """
    monkeypatch.setattr(retry_module, "get_connection", FakeConnection)
    monkeypatch.setattr(retry_module, "BASE_DELAY", 0.001)

    attempts = {"count": 0}

    def work(cur):
        attempts["count"] += 1

        if attempts["count"] == 1:
            raise psycopg.OperationalError("server closed the connection unexpectedly")

        if attempts["count"] == 2:
            raise psycopg.InterfaceError("the connection is closed")

        return "done"

    assert retry_module.run_in_transaction(work) == "done"
    assert attempts["count"] == 3


def test_permanent_connection_failure_ends_with_a_clear_error(monkeypatch):
    """No cluster needed: the connection is replaced by a fake.

    A connection error that never goes away uses up the attempts and ends as
    RetryExhausted with the last error in it, instead of looping.
    """
    monkeypatch.setattr(retry_module, "get_connection", FakeConnection)
    monkeypatch.setattr(retry_module, "MAX_ATTEMPTS", 3)
    monkeypatch.setattr(retry_module, "BASE_DELAY", 0.001)

    attempts = {"count": 0}

    def work(cur):
        attempts["count"] += 1
        raise psycopg.OperationalError("connection failed: password authentication failed")

    with pytest.raises(retry_module.RetryExhausted) as caught:
        retry_module.run_in_transaction(work)

    assert attempts["count"] == 3
    assert "password authentication failed" in str(caught.value)


def test_one_key_per_operation(monkeypatch, capsys):
    """No cluster needed: apply_transfer is replaced by a recorder.

    The CLI creates exactly one key per user operation and hands that same
    key to the layer that runs the attempts.
    """
    source = uuid4()
    destination = uuid4()

    made = []
    seen = []

    def fake_uuid4():
        made.append(uuid4())
        return made[-1]

    def fake_apply_transfer(idempotency_key, source, destination, amount):
        seen.append(idempotency_key)
        return {
            "tx_id": uuid4(),
            "amount": amount,
            "currency": "EGP",
            "sender_balance": Decimal("800.00"),
            "receiver_balance": Decimal("200.00"),
            "replayed": False
        }

    monkeypatch.setattr(banking, "uuid4", fake_uuid4)
    monkeypatch.setattr(banking, "apply_transfer", fake_apply_transfer)

    inputs = iter([str(source), str(destination), "200"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))

    transfer_money()

    output = capsys.readouterr().out

    assert len(made) == 1
    assert seen == [made[0]]
    assert "Transfer completed successfully!" in output


def test_every_attempt_uses_the_same_key(monkeypatch):
    """No cluster needed: the connection is replaced by a fake.

    The key is made once, before the retry loop, so the attempts after a
    40001 send the same key as the first one. A new key per attempt would
    create a second transfer.
    """
    monkeypatch.setattr(retry_module, "get_connection", FakeConnection)
    monkeypatch.setattr(retry_module, "BASE_DELAY", 0.001)

    keys_seen = []
    attempts = {"count": 0}

    def fake_transfer_once(cur, idempotency_key, source, destination, amount):
        attempts["count"] += 1
        keys_seen.append(idempotency_key)

        if attempts["count"] < 3:
            raise psycopg.errors.SerializationFailure("simulated 40001")

        return {
            "tx_id": uuid4(),
            "amount": amount,
            "currency": "EGP",
            "sender_balance": Decimal("800.00"),
            "receiver_balance": Decimal("200.00")
        }

    monkeypatch.setattr(banking, "transfer_once", fake_transfer_once)

    key = uuid4()
    result = apply_transfer(key, uuid4(), uuid4(), Decimal("200.00"))

    assert attempts["count"] == 3
    assert keys_seen == [key, key, key]
    assert result["replayed"] is False


class FakeCursor:
    # enough of a cursor for a work function that only raises
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class FakeConnection:
    # stands in for a connection: no cluster needed
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def cursor(self):
        return FakeCursor()
