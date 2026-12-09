
from psycopg.errors import UniqueViolation
from uuid import UUID 
from psycopg.errors import ForeignKeyViolation
from decimal import Decimal, InvalidOperation
from uuid import uuid4
from app.database import get_connection
from app.retry import run_in_transaction, RetryExhausted
####################################################

def create_customer():
    print("\n===== CREATE CUSTOMER =====")

    full_name = input("Enter full name: ").strip()
    email = input("Enter email: ").strip()
    phone = input("Enter phone: ").strip()

    if not full_name or not email:
        print("Name and email are required.")
        return

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO customers
                    (full_name, email, phone)
                    VALUES (%s, %s, %s)
                    RETURNING customer_id;
                    """,
                    (full_name, email, phone or None)
                )

                customer_id = cur.fetchone()[0]

        print("\nCustomer created successfully!")
        print("Customer ID:", customer_id)

    except UniqueViolation:
        print("\nError: This email already exists.")
    except Exception as error:
        print("\nDatabase error:", error)

############################################################################
def create_account():
    print("\n===== CREATE ACCOUNT =====")

    customer_id_input = input("Enter Customer ID: ").strip()
    currency = input("Enter currency (default EGP): ").strip().upper()

    if not currency:
        currency = "EGP"

    try:
        customer_id = UUID(customer_id_input)
    except ValueError:
        print("Error: Invalid Customer ID format.")
        return

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO accounts (customer_id, currency)
                    VALUES (%s, %s)
                    RETURNING
                        account_id,
                        account_number,
                        balance,
                        currency,
                        status;
                    """,
                    (customer_id, currency)
                )

                account = cur.fetchone()

        print("\nAccount created successfully!")
        print("Account ID:", account[0])
        print("Account Number:", account[1])
        print("Balance:", account[2])
        print("Currency:", account[3])
        print("Status:", account[4])

    except ForeignKeyViolation:
        print("Error: Customer does not exist.")
    except Exception as error:
        print("Database error:", error)
####################################################################################

def get_account():
    print("\n===== GET ACCOUNT =====")

    account_id = input("Enter Account ID: ").strip()

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        account_id,
                        account_number,
                        customer_id,
                        currency,
                        balance,
                        status
                    FROM accounts
                    WHERE account_id = %s;
                    """,
                    (account_id,)
                )

                account = cur.fetchone()

        if account is None:
            print("Account not found.")
            return

        print("\n===== ACCOUNT DETAILS =====")
        print("Account ID:", account[0])
        print("Account Number:", account[1])
        print("Customer ID:", account[2])
        print("Currency:", account[3])
        print("Balance:", account[4])
        print("Status:", account[5])

    except Exception as error:
        print("Database error:", error)
########################################################################################

def get_balance():
    print("\n===== GET BALANCE =====")

    account_id = input("Enter Account ID: ").strip()

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT balance, currency
                    FROM accounts
                    WHERE account_id = %s;
                    """,
                    (account_id,)
                )

                result = cur.fetchone()

        if result is None:
            print("Account not found.")
            return

        print("\n===== ACCOUNT BALANCE =====")
        print("Balance:", result[0])
        print("Currency:", result[1])

    except Exception as error:
        print("Database error:", error)
#############################################################################
class AlreadyRecorded(Exception):
    # the key is already in bank_transactions: the operation already happened
    pass
#############################################################################


def transfer_once(cur, idempotency_key, source, destination, amount):
    # one attempt of the transfer, in the caller's transaction

    # 1. Check both accounts
    cur.execute("""
        SELECT account_id, account_number, currency, status
        FROM accounts
        WHERE account_id IN (%s, %s)
    """, (source, destination))

    accounts = {
        row[0]: {
            "account_number": row[1],
            "currency": row[2],
            "status": row[3]
        }
        for row in cur.fetchall()
    }

    if len(accounts) != 2:
        raise ValueError("Account not found.")

    if accounts[source]["status"] != "ACTIVE":
        raise ValueError("Sender is not ACTIVE.")

    if accounts[destination]["status"] != "ACTIVE":
        raise ValueError("Receiver is not ACTIVE.")

    currency = accounts[source]["currency"]

    if currency != accounts[destination]["currency"]:
        raise ValueError("Currencies do not match.")

    # 2. Reserve the key before any money moves. The row is part of this
    #    transaction, so a failure further down removes it again. No row back
    #    means the key was used before: stop, the caller reports the stored row.
    cur.execute("""
        INSERT INTO bank_transactions
        (
            idempotency_key,
            tx_type,
            source_account_id,
            destination_account_id,
            amount,
            currency,
            status
        )
        VALUES
        (%s, 'TRANSFER', %s, %s,
         %s, %s, 'PENDING')
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING tx_id
    """, (
        idempotency_key,
        source,
        destination,
        amount,
        currency
    ))

    claim = cur.fetchone()

    if claim is None:
        raise AlreadyRecorded(idempotency_key)

    tx_id = claim[0]

    # 3. Move the money. The accounts are touched in account-number order, so
    #    two transfers in opposite directions lock the rows in the same order.
    def debit_sender():
        cur.execute("""
            UPDATE accounts
            SET balance = balance - %s
            WHERE account_id = %s
              AND status = 'ACTIVE'
              AND balance >= %s
            RETURNING balance
        """, (amount, source, amount))

        return cur.fetchone()

    def credit_receiver():
        cur.execute("""
            UPDATE accounts
            SET balance = balance + %s
            WHERE account_id = %s
              AND status = 'ACTIVE'
              AND currency = %s
            RETURNING balance
        """, (amount, destination, currency))

        return cur.fetchone()

    if accounts[source]["account_number"] <= accounts[destination]["account_number"]:
        sender_row = debit_sender()
        receiver_row = credit_receiver()
    else:
        receiver_row = credit_receiver()
        sender_row = debit_sender()

    # 4. Check what the two updates did
    if sender_row is None:
        raise ValueError("Insufficient balance.")

    sender_balance = sender_row[0]

    if receiver_row is None:
        raise ValueError("Receiver unavailable.")

    receiver_balance = receiver_row[0]

    # 5. Save debit and credit entries
    cur.execute("""
        INSERT INTO ledger_entries
        (
            tx_id, account_id, direction,
            amount, balance_after
        )
        VALUES
        (%s, %s, 'DEBIT', %s, %s),
        (%s, %s, 'CREDIT', %s, %s)
    """, (
        tx_id, source, amount, sender_balance,
        tx_id, destination, amount, receiver_balance
    ))

    # 6. The reserved row becomes the finished transaction
    cur.execute("""
        UPDATE bank_transactions
        SET status = 'COMPLETED'
        WHERE tx_id = %s
    """, (tx_id,))

    return {
        "tx_id": tx_id,
        "amount": amount,
        "currency": currency,
        "status": "COMPLETED",
        "sender_balance": sender_balance,
        "receiver_balance": receiver_balance
    }
#############################################################################


def read_existing_transfer(cur, idempotency_key, source, destination, amount):
    # the transfer this key already produced

    cur.execute("""
        SELECT
            tx_id,
            tx_type,
            source_account_id,
            destination_account_id,
            amount,
            currency,
            status
        FROM bank_transactions
        WHERE idempotency_key = %s
    """, (idempotency_key,))

    stored = cur.fetchone()

    if stored is None:
        raise ValueError("Idempotency key was not found after a conflict.")

    (tx_id, tx_type, stored_source, stored_destination,
     stored_amount, stored_currency, stored_status) = stored

    # the same key with a different request is a client mistake, not a replay
    if (tx_type != "TRANSFER"
            or stored_source != source
            or stored_destination != destination
            or stored_amount != amount):
        raise ValueError("Idempotency key was already used for a different transfer.")

    # current balances of both accounts
    cur.execute("""
        SELECT account_id, balance
        FROM accounts
        WHERE account_id IN (%s, %s)
    """, (source, destination))

    balances = {
        row[0]: row[1]
        for row in cur.fetchall()
    }

    return {
        "tx_id": tx_id,
        "amount": stored_amount,
        "currency": stored_currency,
        "status": stored_status,
        "sender_balance": balances.get(source),
        "receiver_balance": balances.get(destination)
    }
#############################################################################


def apply_transfer(idempotency_key, source, destination, amount):
    # the retry loop plus the idempotent replay
    try:
        result = run_in_transaction(
            lambda cur: transfer_once(
                cur, idempotency_key, source, destination, amount
            )
        )
        result["replayed"] = False
        return result

    except (AlreadyRecorded, UniqueViolation):
        # the key is already there, so the operation happened and whatever the
        # losing attempt wrote was rolled back. Read the stored row and report it.
        result = run_in_transaction(
            lambda cur: read_existing_transfer(
                cur, idempotency_key, source, destination, amount
            )
        )
        result["replayed"] = True
        return result
#############################################################################


def transfer_money():
    print("\n===== TRANSFER MONEY =====")

    source_input = input("Sender Account ID: ").strip()
    destination_input = input("Receiver Account ID: ").strip()
    amount_input = input("Amount: ").strip()

    try:
        source = UUID(source_input)
        destination = UUID(destination_input)
        amount = Decimal(amount_input)

        if not amount.is_finite() or amount <= 0:
            print("Error: Amount must be positive.")
            return

        if amount.as_tuple().exponent < -2:
            print("Error: Maximum 2 decimal places.")
            return

        if source == destination:
            print("Error: Cannot transfer to the same account.")
            return

    except (ValueError, InvalidOperation):
        print("Error: Invalid account ID or amount.")
        return

    # one key per user operation, made before the retry loop so every attempt
    # sends the same one
    idempotency_key = uuid4()

    try:
        result = apply_transfer(idempotency_key, source, destination, amount)

    except ValueError as error:
        print("Transfer rejected:", error)
        return

    except RetryExhausted as error:
        print("Transfer failed:", error)
        return

    except Exception as error:
        print("Transfer failed:", error)
        return

    if result["replayed"]:
        print("\nThis transfer was already recorded (same idempotency key).")
        print("Transaction ID:", result["tx_id"])
        print("Status:", result["status"])
    else:
        print("\nTransfer completed successfully!")
        print("Transaction ID:", result["tx_id"])

    print("Amount:", result["amount"], result["currency"])
    print("Sender Balance:", result["sender_balance"])
    print("Receiver Balance:", result["receiver_balance"])



####################################################################################
def main():
    while True:
        print("\n========== BANKING SYSTEM ==========")
        print("1. Create Customer")
        print("2. Create Account")
        print("3. Get Account")
        print("4. Get Balance")
        print("5. Transfer Money")
        print("0. Exit")

        choice = input("\nEnter your choice: ").strip()

        if choice == "1":
            create_customer()

        elif choice == "2":
            create_account()

        elif choice == "3":
            get_account()

        elif choice == "4":
            get_balance()

        elif choice == "5":
           transfer_money()    

        elif choice == "0":
            print("Goodbye!")
            break

        else:
            print("Invalid choice. Please try again.")
            

if __name__ == "__main__":
    main()
