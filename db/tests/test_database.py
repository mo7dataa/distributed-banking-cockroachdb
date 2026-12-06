"""Constraint, rollback and integrity tests for the bank schema.

Run:  pip install "psycopg[binary]"
      DATABASE_URL="postgresql://root@localhost:26257/bank?sslmode=disable" python db/tests/test_database.py
Needs the schema applied (db/migrate.sh). Creates its own customers/accounts (prefix 'test_'),
so it can run against a seeded database. Exit code 0 = all passed.
"""
import os, re, sys, uuid, pathlib
from decimal import Decimal
import psycopg
from psycopg import errors as E

DSN = os.environ.get("DATABASE_URL", "postgresql://root@localhost:26257/bank?sslmode=disable")
VALIDATE = pathlib.Path(__file__).resolve().parents[1] / "validation" / "validate.sql"
results = []

def conn():
    return psycopg.connect(DSN, autocommit=False)

def run_txn(fn, retries=5):
    """Run fn(cursor) in one transaction; retry on serialization failure (SQLSTATE 40001)."""
    for _ in range(retries):
        with conn() as c:
            try:
                with c.cursor() as cur:
                    out = fn(cur)
                c.commit()
                return out
            except E.SerializationFailure:
                c.rollback()
                continue
    raise RuntimeError("too many retries")

def new_account(balance=0):
    def f(cur):
        email = f"test_{uuid.uuid4().hex[:12]}@example.com"
        cur.execute("INSERT INTO customers (full_name, email) VALUES ('test user', %s) RETURNING customer_id", (email,))
        cid = cur.fetchone()[0]
        cur.execute("INSERT INTO accounts (customer_id) VALUES (%s) RETURNING account_id", (cid,))
        aid = cur.fetchone()[0]
        if balance:
            deposit_in(cur, aid, Decimal(balance))
        return aid
    return run_txn(f)

def deposit_in(cur, aid, amount, key=None):
    cur.execute("INSERT INTO bank_transactions (idempotency_key, tx_type, destination_account_id, amount)"
                " VALUES (%s,'DEPOSIT',%s,%s) RETURNING tx_id", (key or uuid.uuid4(), aid, amount))
    tx = cur.fetchone()[0]
    cur.execute("UPDATE accounts SET balance = balance + %s WHERE account_id = %s RETURNING balance", (amount, aid))
    bal = cur.fetchone()[0]
    cur.execute("INSERT INTO ledger_entries (tx_id, account_id, direction, amount, balance_after)"
                " VALUES (%s,%s,'CREDIT',%s,%s)", (tx, aid, amount, bal))

def transfer_in(cur, src, dst, amount, key=None):
    """The reference transfer: ONE SQL transaction, smaller account_id updated first."""
    amount = Decimal(amount)
    cur.execute("INSERT INTO bank_transactions (idempotency_key, tx_type, source_account_id, destination_account_id, amount)"
                " VALUES (%s,'TRANSFER',%s,%s,%s) RETURNING tx_id", (key or uuid.uuid4(), src, dst, amount))
    tx = cur.fetchone()[0]
    bal = {}
    for aid, delta, d in sorted([(src, -amount, 'DEBIT'), (dst, amount, 'CREDIT')], key=lambda x: str(x[0])):
        cur.execute("UPDATE accounts SET balance = balance + %s WHERE account_id = %s RETURNING balance", (delta, aid))
        bal[aid] = cur.fetchone()[0]
    cur.execute("INSERT INTO ledger_entries (tx_id, account_id, direction, amount, balance_after) VALUES"
                " (%s,%s,'DEBIT',%s,%s),(%s,%s,'CREDIT',%s,%s)",
                (tx, src, amount, bal[src], tx, dst, amount, bal[dst]))
    return tx

def balance(aid):
    return run_txn(lambda cur: (cur.execute("SELECT balance FROM accounts WHERE account_id=%s", (aid,)), cur.fetchone()[0])[1])

def case(name):
    def deco(fn):
        try:
            fn(); results.append((name, True, ""))
        except Exception as e:
            results.append((name, False, f"{type(e).__name__}: {e}"))
        return fn
    return deco

def expect(exc, sql, params=()):
    """The statement must be rejected with exception class `exc`."""
    with conn() as c:
        try:
            c.execute(sql, params)
        except exc:
            c.rollback(); return
        except Exception as e:
            raise AssertionError(f"expected {exc.__name__}, got {type(e).__name__}: {e}")
        c.rollback()
    raise AssertionError(f"statement was ACCEPTED but should fail with {exc.__name__}")

A = new_account(1000); B = new_account(100)
ZERO = uuid.uuid4()

# ---- constraint tests --------------------------------------------------------------------
@case("balance cannot be negative (CHECK)")
def _(): expect(E.CheckViolation, "UPDATE accounts SET balance = -1 WHERE account_id = %s", (A,))
@case("invalid account status rejected")
def _(): expect(E.CheckViolation, "UPDATE accounts SET status = 'BROKEN' WHERE account_id = %s", (A,))
@case("currency must be 3 chars")
def _(): expect(E.CheckViolation, "UPDATE accounts SET currency = 'EG' WHERE account_id = %s", (A,))
@case("duplicate email rejected (UNIQUE)")
def _():
    def f(cur):
        cur.execute("INSERT INTO customers (full_name,email) VALUES ('a','dup_test@example.com') ON CONFLICT DO NOTHING")
    run_txn(f)
    expect(E.UniqueViolation, "INSERT INTO customers (full_name,email) VALUES ('b','dup_test@example.com')")
@case("blank customer name rejected")
def _(): expect(E.CheckViolation, "INSERT INTO customers (full_name,email) VALUES ('   ','blank_test@example.com')")
@case("transfer amount must be > 0")
def _(): expect(E.CheckViolation, "INSERT INTO bank_transactions (idempotency_key,tx_type,source_account_id,destination_account_id,amount) VALUES (gen_random_uuid(),'TRANSFER',%s,%s,0)", (A, B))
@case("negative amount rejected")
def _(): expect(E.CheckViolation, "INSERT INTO bank_transactions (idempotency_key,tx_type,source_account_id,destination_account_id,amount) VALUES (gen_random_uuid(),'TRANSFER',%s,%s,-5)", (A, B))
@case("transfer to the same account rejected")
def _(): expect(E.CheckViolation, "INSERT INTO bank_transactions (idempotency_key,tx_type,source_account_id,destination_account_id,amount) VALUES (gen_random_uuid(),'TRANSFER',%s,%s,10)", (A, A))
@case("DEPOSIT with a source account rejected")
def _(): expect(E.CheckViolation, "INSERT INTO bank_transactions (idempotency_key,tx_type,source_account_id,destination_account_id,amount) VALUES (gen_random_uuid(),'DEPOSIT',%s,%s,10)", (A, B))
@case("WITHDRAW with a destination account rejected")
def _(): expect(E.CheckViolation, "INSERT INTO bank_transactions (idempotency_key,tx_type,source_account_id,destination_account_id,amount) VALUES (gen_random_uuid(),'WITHDRAW',%s,%s,10)", (A, B))
@case("TRANSFER missing destination rejected")
def _(): expect(E.CheckViolation, "INSERT INTO bank_transactions (idempotency_key,tx_type,source_account_id,amount) VALUES (gen_random_uuid(),'TRANSFER',%s,10)", (A,))
@case("unknown tx_type / status rejected")
def _():
    expect(E.CheckViolation, "INSERT INTO bank_transactions (idempotency_key,tx_type,destination_account_id,amount) VALUES (gen_random_uuid(),'GIFT',%s,10)", (A,))
    expect(E.CheckViolation, "INSERT INTO bank_transactions (idempotency_key,tx_type,destination_account_id,amount,status) VALUES (gen_random_uuid(),'DEPOSIT',%s,10,'DONE')", (A,))
@case("transfer to a non-existent account rejected (FK)")
def _(): expect(E.ForeignKeyViolation, "INSERT INTO bank_transactions (idempotency_key,tx_type,source_account_id,destination_account_id,amount) VALUES (gen_random_uuid(),'TRANSFER',%s,gen_random_uuid(),10)", (A,))
@case("account for a non-existent customer rejected (FK)")
def _(): expect(E.ForeignKeyViolation, "INSERT INTO accounts (customer_id) VALUES (gen_random_uuid())")
@case("invalid ledger direction / amount rejected")
def _():
    tx = run_txn(lambda cur: (cur.execute("SELECT tx_id FROM bank_transactions WHERE destination_account_id=%s LIMIT 1", (A,)), cur.fetchone()[0])[1])
    expect(E.CheckViolation, "INSERT INTO ledger_entries (tx_id,account_id,direction,amount,balance_after) VALUES (%s,%s,'SIDEWAYS',1,1)", (tx, A))
    expect(E.CheckViolation, "INSERT INTO ledger_entries (tx_id,account_id,direction,amount,balance_after) VALUES (%s,%s,'CREDIT',0,1)", (tx, A))

# ---- business-rule / rollback tests ------------------------------------------------------
@case("insufficient balance: transfer rejected, nothing changes")
def _():
    a0, b0 = balance(A), balance(B)
    key = uuid.uuid4()
    try:
        run_txn(lambda cur: transfer_in(cur, A, B, a0 + 1, key))
        raise AssertionError("overdraft was accepted")
    except E.CheckViolation:
        pass
    assert balance(A) == a0 and balance(B) == b0, "balances changed after rejected transfer"
    n = run_txn(lambda cur: (cur.execute("SELECT count(*) FROM bank_transactions WHERE idempotency_key=%s", (key,)), cur.fetchone()[0])[1])
    assert n == 0, "failed transfer left a bank_transactions row"

@case("rollback: failure half-way leaves no partial transfer")
def _():
    a0, b0 = balance(A), balance(B)
    key = uuid.uuid4()
    with conn() as c:
        try:
            cur = c.cursor()
            cur.execute("INSERT INTO bank_transactions (idempotency_key,tx_type,source_account_id,destination_account_id,amount) VALUES (%s,'TRANSFER',%s,%s,10)", (key, A, B))
            cur.execute("UPDATE accounts SET balance = balance - 10 WHERE account_id=%s", (A,))
            cur.execute("UPDATE accounts SET balance = balance + 10 WHERE account_id=%s", (B,))
            cur.execute("INSERT INTO ledger_entries (tx_id,account_id,direction,amount,balance_after) VALUES (gen_random_uuid(),%s,'DEBIT',10,1)", (A,))  # FK violation
            c.commit()
            raise AssertionError("broken transaction committed")
        except E.ForeignKeyViolation:
            c.rollback()
    assert balance(A) == a0 and balance(B) == b0, "partial update survived rollback"

@case("valid transfer: balances, ledger and totals are correct")
def _():
    a0, b0 = balance(A), balance(B)
    tx = run_txn(lambda cur: transfer_in(cur, A, B, 250))
    assert balance(A) == a0 - 250 and balance(B) == b0 + 250
    rows = run_txn(lambda cur: (cur.execute("SELECT direction FROM ledger_entries WHERE tx_id=%s ORDER BY direction", (tx,)), cur.fetchall())[1])
    assert [r[0] for r in rows] == ['CREDIT', 'DEBIT']

@case("idempotency: same key cannot create a second transfer")
def _():
    key = uuid.uuid4(); a0 = balance(A)
    run_txn(lambda cur: transfer_in(cur, A, B, 5, key))
    try:
        run_txn(lambda cur: transfer_in(cur, A, B, 5, key)); raise AssertionError("duplicate accepted")
    except E.UniqueViolation:
        pass
    assert balance(A) == a0 - 5, "duplicate request charged twice"

# ---- integrity queries (validate.sql) ----------------------------------------------------
text = VALIDATE.read_text()
for block in re.split(r"^-- CHECK: ", text, flags=re.M)[1:]:
    title, _, body = block.partition("\n")
    sql = "\n".join(l for l in body.splitlines() if not l.startswith("--")).strip().rstrip(";")
    @case(f"validate: {title.strip()}")
    def _(sql=sql, title=title):
        rows = run_txn(lambda cur: (cur.execute(sql), cur.fetchall())[1])
        assert not rows, f"{len(rows)} violating row(s), e.g. {rows[0]}"

# ---- report ------------------------------------------------------------------------------
w = max(len(n) for n, _, _ in results)
for n, ok, msg in results:
    print(f"{'PASS' if ok else 'FAIL'}  {n.ljust(w)}  {msg}")
failed = [r for r in results if not r[1]]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
