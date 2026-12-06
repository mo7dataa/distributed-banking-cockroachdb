-- Integrity checks. EVERY query below must return ZERO rows when the data is healthy.
-- Run: cockroach sql --insecure --host=<host>:26257 -d bank -f db/validation/validate.sql
-- (db/tests/test_database.py runs these automatically; each block starts with "-- CHECK:")

-- CHECK: balance equals ledger net (credits - debits) for every account
SELECT a.account_id, a.balance, COALESCE(l.net, 0) AS ledger_net
FROM accounts a
LEFT JOIN (SELECT account_id,
                  SUM(CASE direction WHEN 'CREDIT' THEN amount ELSE -amount END) AS net
           FROM ledger_entries GROUP BY account_id) l USING (account_id)
WHERE a.balance <> COALESCE(l.net, 0);

-- CHECK: no negative balances
SELECT account_id, balance FROM accounts WHERE balance < 0;

-- CHECK: every COMPLETED TRANSFER has exactly one DEBIT and one CREDIT of the same amount
SELECT t.tx_id
FROM bank_transactions t
LEFT JOIN ledger_entries l ON l.tx_id = t.tx_id
WHERE t.tx_type = 'TRANSFER' AND t.status = 'COMPLETED'
GROUP BY t.tx_id, t.amount
HAVING count(*) <> 2
    OR count(*) FILTER (WHERE l.direction = 'DEBIT'  AND l.amount = t.amount) <> 1
    OR count(*) FILTER (WHERE l.direction = 'CREDIT' AND l.amount = t.amount) <> 1;

-- CHECK: every COMPLETED DEPOSIT/WITHDRAW has exactly one ledger entry
SELECT t.tx_id
FROM bank_transactions t
LEFT JOIN ledger_entries l ON l.tx_id = t.tx_id
WHERE t.tx_type IN ('DEPOSIT', 'WITHDRAW') AND t.status = 'COMPLETED'
GROUP BY t.tx_id
HAVING count(l.entry_id) <> 1;

-- CHECK: FAILED / PENDING transactions have no ledger entries
SELECT t.tx_id
FROM bank_transactions t JOIN ledger_entries l ON l.tx_id = t.tx_id
WHERE t.status <> 'COMPLETED';

-- CHECK: ledger entries of a transaction touch only that transaction's accounts
SELECT l.entry_id
FROM ledger_entries l JOIN bank_transactions t ON t.tx_id = l.tx_id
WHERE l.account_id NOT IN (COALESCE(t.source_account_id, t.destination_account_id),
                           COALESCE(t.destination_account_id, t.source_account_id));

-- CHECK: transfers never mix currencies
SELECT t.tx_id
FROM bank_transactions t
JOIN accounts s ON s.account_id = t.source_account_id
JOIN accounts d ON d.account_id = t.destination_account_id
WHERE t.tx_type = 'TRANSFER' AND (s.currency <> d.currency OR s.currency <> t.currency);

-- CHECK: balance_after of the latest ledger entry equals the account balance
SELECT a.account_id, a.balance, x.balance_after
FROM accounts a
JOIN (SELECT DISTINCT ON (account_id) account_id, balance_after
      FROM ledger_entries ORDER BY account_id, created_at DESC, entry_id) x USING (account_id)
WHERE a.balance <> x.balance_after;

-- Informational (not a pass/fail check): total money in the system
-- SELECT currency, sum(balance) FROM accounts GROUP BY currency;
