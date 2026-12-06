-- Seed data: 10 customers, 2 accounts each, opening balance 1000 / 5000 EGP.
-- Opening balances are written as DEPOSIT + ledger entry so the books reconcile.
-- Safe to re-run: does nothing if accounts already exist.
SET database = bank;

INSERT INTO customers (full_name, email)
SELECT 'Customer ' || i, 'customer' || i || '@example.com'
FROM generate_series(1, 10) AS i
ON CONFLICT (email) DO NOTHING;

INSERT INTO accounts (customer_id, balance)
SELECT c.customer_id, CASE WHEN n = 1 THEN 1000 ELSE 5000 END
FROM customers c, generate_series(1, 2) AS n
WHERE NOT EXISTS (SELECT 1 FROM accounts);

INSERT INTO bank_transactions (idempotency_key, tx_type, destination_account_id, amount)
SELECT gen_random_uuid(), 'DEPOSIT', a.account_id, a.balance
FROM accounts a
WHERE NOT EXISTS (SELECT 1 FROM ledger_entries l WHERE l.account_id = a.account_id);

INSERT INTO ledger_entries (tx_id, account_id, direction, amount, balance_after)
SELECT t.tx_id, t.destination_account_id, 'CREDIT', t.amount, t.amount
FROM bank_transactions t
WHERE t.tx_type = 'DEPOSIT'
  AND NOT EXISTS (SELECT 1 FROM ledger_entries l WHERE l.tx_id = t.tx_id);
