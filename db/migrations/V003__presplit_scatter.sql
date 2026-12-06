-- V003 - pre-split and scatter ranges for the load test
-- Part of the 'bank' schema (CockroachDB v23.1). Idempotent.

SET database = bank;

-- -----------------------------------------------------------------------------
-- 6) Pre-split + scatter (for the demo / load test)
--    UUID keys distribute evenly ONCE THERE IS ENOUGH DATA. A freshly created,
--    small table is a single range with a single leaseholder, so all load would
--    hit one node. We split the key space into 16 ranges and scatter them so the
--    load test uses every node from the first request.
-- -----------------------------------------------------------------------------
ALTER TABLE accounts          SPLIT AT SELECT (lpad(to_hex(i * 16), 2, '0') || '000000-0000-0000-0000-000000000000')::UUID FROM generate_series(1, 15) AS i;
ALTER TABLE bank_transactions SPLIT AT SELECT (lpad(to_hex(i * 16), 2, '0') || '000000-0000-0000-0000-000000000000')::UUID FROM generate_series(1, 15) AS i;
ALTER TABLE ledger_entries    SPLIT AT SELECT (lpad(to_hex(i * 16), 2, '0') || '000000-0000-0000-0000-000000000000')::UUID FROM generate_series(1, 15) AS i;
ALTER TABLE accounts          SCATTER;
ALTER TABLE bank_transactions SCATTER;
ALTER TABLE ledger_entries    SCATTER;

