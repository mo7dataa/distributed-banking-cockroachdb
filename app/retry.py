# One unit of work, retried when CockroachDB aborts it or the connection dies.
#
# CockroachDB uses optimistic concurrency control. When two transactions touch
# the same row, one of them is aborted with SQLSTATE 40001 (serialization
# failure) or 40003 (statement completion unknown: the commit went out but its
# outcome was not reported). A stopped node or a socket that HAProxy drops shows
# up as psycopg.OperationalError instead. All of them are worth another attempt,
# in a new transaction on a new connection.

import random
import threading
import time

import psycopg

from app.database import get_connection


MAX_ATTEMPTS = 15
BASE_DELAY = 0.05      # 50 ms
MAX_DELAY = 2.0        # 2 s

RETRYABLE_SQLSTATES = ("40001", "40003")
RETRYABLE_TYPES = (psycopg.OperationalError, psycopg.InterfaceError)


class RetryExhausted(Exception):
    # gave up after MAX_ATTEMPTS tries

    def __init__(self, attempts, last_error):
        self.attempts = attempts
        self.last_error = last_error
        super().__init__(
            "Gave up after %s attempts: %s" % (attempts, last_error)
        )


class RetryStats:
    # counters, also read by tests/test_idempotency.py and scripts/stress_test.py

    def __init__(self):
        self.lock = threading.Lock()
        self.transactions = 0   # units of work that succeeded
        self.retries = 0        # attempts that hit a retryable error
        self.exhausted = 0      # units of work that ran out of attempts

    def add(self, field, amount=1):
        with self.lock:
            setattr(self, field, getattr(self, field) + amount)

    def as_dict(self):
        with self.lock:
            return {
                "transactions": self.transactions,
                "retries": self.retries,
                "exhausted": self.exhausted
            }


stats = RetryStats()


def is_retryable(error):
    # psycopg puts the SQLSTATE in .sqlstate; a lost connection often has none
    return (
        isinstance(error, RETRYABLE_TYPES)
        or getattr(error, "sqlstate", None) in RETRYABLE_SQLSTATES
    )


def backoff_delay(attempt):
    # 0..50 ms, then 0..100 ms, 0..200 ms ... jittered so clients do not retry together
    delay = min(MAX_DELAY, BASE_DELAY * (2 ** (attempt - 1)))
    return random.uniform(0, delay)


def run_in_transaction(work):
    # work(cur) runs in one transaction, on a new connection every attempt
    last_error = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with get_connection() as conn:
                with conn.cursor() as cur:
                    result = work(cur)
            # the connection context commits on the way out
            stats.add("transactions")
            return result

        except psycopg.Error as error:
            if not is_retryable(error):
                raise

            last_error = error
            stats.add("retries")

            if attempt == MAX_ATTEMPTS:
                break

            time.sleep(backoff_delay(attempt))

    stats.add("exhausted")
    raise RetryExhausted(MAX_ATTEMPTS, last_error)
