from uuid import uuid4
from app.banking import create_customer
from app.database import get_connection
from app.banking import create_account
from app.banking import get_account, get_balance
from decimal import Decimal
from app.banking import transfer_money
#####################################################
def test_create_customer(monkeypatch, capsys):

    # Create a different email for each test run
    email = f"test-{uuid4().hex}@example.com"

    # Simulate user input in the CLI
    inputs = iter([
        "Test Customer",
        email,
        "01012345678"
    ])

    monkeypatch.setattr(
        "builtins.input",
        lambda prompt: next(inputs)
    )

    # Run the actual CLI function
    create_customer()

    # Capture what the CLI printed
    output = capsys.readouterr().out
    assert "Customer created successfully!" in output
    
    # Verify the customer exists in CockroachDB
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT full_name, email
                FROM customers
                WHERE email = %s
                """,
                (email,)
            )

            customer = cur.fetchone()

    assert customer is not None
    assert customer[0] == "Test Customer"
    assert customer[1] == email
###########################################################################

def test_create_account(monkeypatch, capsys):

    # Create a customer for the test
    email = f"account-test-{uuid4().hex}@example.com"

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO customers (full_name, email)
                VALUES (%s, %s)
                RETURNING customer_id
                """,
                ("Account Test Customer", email)
            )
            customer_id = cur.fetchone()[0]

    # Simulate CLI inputs
    inputs = iter([str(customer_id), "EGP"])

    monkeypatch.setattr(
        "builtins.input",
        lambda prompt: next(inputs)
    )

    # Run the actual CLI function
    create_account()

    output = capsys.readouterr().out
    assert "Account created successfully!" in output

    # Verify the account in CockroachDB
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT balance, status, currency
                FROM accounts
                WHERE customer_id = %s
                """,
                (customer_id,)
            )
            account = cur.fetchone()

    assert account is not None
    assert account[0] == 0
    assert account[1] == "ACTIVE"
    assert account[2] == "EGP"
###############################################################################################################

def test_get_account(monkeypatch, capsys):

    # Create a test customer and account
    email = f"get-account-{uuid4().hex}@example.com"

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO customers (full_name, email)
                VALUES (%s, %s)
                RETURNING customer_id
                """,
                ("Get Account Test", email)
            )
            customer_id = cur.fetchone()[0]

            cur.execute(
                """
                INSERT INTO accounts (customer_id)
                VALUES (%s)
                RETURNING account_id, account_number
                """,
                (customer_id,)
            )
            account_id, account_number = cur.fetchone()

    # Simulate entering Account ID in CLI
    monkeypatch.setattr(
        "builtins.input",
        lambda prompt: str(account_id)
    )

    # Run actual CLI function
    get_account()

    output = capsys.readouterr().out

    assert "ACCOUNT DETAILS" in output
    assert str(account_id) in output
    assert account_number in output
    assert "ACTIVE" in output


def test_get_balance(monkeypatch, capsys):

    # Create a test customer and account
    email = f"get-balance-{uuid4().hex}@example.com"

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO customers (full_name, email)
                VALUES (%s, %s)
                RETURNING customer_id
                """,
                ("Get Balance Test", email)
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
            account_id = cur.fetchone()[0]

    # Simulate entering Account ID
    monkeypatch.setattr(
        "builtins.input",
        lambda prompt: str(account_id)
    )

    # Run actual CLI function
    get_balance()

    output = capsys.readouterr().out

    assert "ACCOUNT BALANCE" in output
    assert "0.00" in output
    assert "EGP" in output
#################################

def test_successful_transfer(monkeypatch, capsys):

    # Create two test customers and accounts
    account_ids = []

    with get_connection() as conn:
        with conn.cursor() as cur:
            for name in ["Sender", "Receiver"]:
                email = f"{name.lower()}-{uuid4().hex}@example.com"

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

            # Deposit 1000 EGP for testing
            cur.execute("""
                UPDATE accounts
                SET balance = balance + 1000
                WHERE account_id = %s
                RETURNING balance
            """, (sender,))

            starting_balance = cur.fetchone()[0]

            # Record the opening deposit
            cur.execute("""
                INSERT INTO bank_transactions
                (idempotency_key, tx_type,
                 destination_account_id, amount, status)
                VALUES (%s, 'DEPOSIT', %s, 1000, 'COMPLETED')
                RETURNING tx_id
            """, (uuid4(), sender))

            deposit_tx_id = cur.fetchone()[0]

            cur.execute("""
                INSERT INTO ledger_entries
                (tx_id, account_id, direction, amount, balance_after)
                VALUES (%s, %s, 'CREDIT', 1000, %s)
            """, (deposit_tx_id, sender, starting_balance))

    # Simulate user input in the CLI
    inputs = iter([
        str(sender),
        str(receiver),
        "200"
    ])

    monkeypatch.setattr(
        "builtins.input",
        lambda prompt: next(inputs)
    )

    # Run the real CLI transfer function
    transfer_money()

    output = capsys.readouterr().out
    assert "Transfer completed successfully!" in output

    # Verify balances and ledger
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT balance FROM accounts
                WHERE account_id = %s
            """, (sender,))
            sender_balance = cur.fetchone()[0]

            cur.execute("""
                SELECT balance FROM accounts
                WHERE account_id = %s
            """, (receiver,))
            receiver_balance = cur.fetchone()[0]

            cur.execute("""
                SELECT t.tx_id
                FROM bank_transactions t
                WHERE t.tx_type = 'TRANSFER'
                  AND t.source_account_id = %s
                  AND t.destination_account_id = %s
            """, (sender, receiver))

            transfer_tx = cur.fetchone()
            assert transfer_tx is not None

            cur.execute("""
                SELECT account_id, direction, amount
                FROM ledger_entries
                WHERE tx_id = %s
            """, (transfer_tx[0],))

            entries = set(cur.fetchall())

    assert sender_balance == Decimal("800.00")
    assert receiver_balance == Decimal("200.00")
    assert entries == {
        (sender, "DEBIT", Decimal("200.00")),
        (receiver, "CREDIT", Decimal("200.00"))
    }
############################################################3

def test_insufficient_balance(monkeypatch, capsys):

    # Create two empty accounts
    account_ids = []

    with get_connection() as conn:
        with conn.cursor() as cur:
            for name in ["Poor Sender", "Receiver"]:
                email = f"insufficient-{uuid4().hex}@example.com"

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

    # Simulate the CLI inputs
    inputs = iter([str(sender), str(receiver), "200"])

    monkeypatch.setattr(
        "builtins.input",
        lambda prompt: next(inputs)
    )

    # Run the actual transfer function
    transfer_money()

    output = capsys.readouterr().out

    assert "Insufficient balance" in output

    # Verify no money moved and no transfer was recorded
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT account_id, balance
                FROM accounts
                WHERE account_id IN (%s, %s)
            """, (sender, receiver))

            balances = dict(cur.fetchall())

            cur.execute("""
                SELECT COUNT(*)
                FROM bank_transactions
                WHERE tx_type = 'TRANSFER'
                  AND source_account_id = %s
                  AND destination_account_id = %s
            """, (sender, receiver))

            transfer_count = cur.fetchone()[0]

    assert balances[sender] == Decimal("0.00")
    assert balances[receiver] == Decimal("0.00")
    assert transfer_count == 0
##########################
#python -m pytest tests/test_banking_cli.py -v