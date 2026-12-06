import collections
import psycopg

DSN = "postgresql://root@localhost:26257/bank?sslmode=disable"


def test_basic_connection():
    with psycopg.connect(DSN) as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1


def test_data_exists():
    with psycopg.connect(DSN) as conn:
        n = conn.execute("SELECT count(*) FROM accounts").fetchone()[0]
        assert n > 0


def test_load_balancing():
    hits = collections.Counter()
    for _ in range(30):
        with psycopg.connect(DSN) as conn:
            node = conn.execute("SELECT crdb_internal.node_id()").fetchone()[0]
            hits[node] += 1
    print("Connections per node:", dict(hits))
    assert len(hits) == 3, "HAProxy is not using all 3 nodes"


if __name__ == "__main__":
    for t in (test_basic_connection, test_data_exists, test_load_balancing):
        t()
        print("PASS:", t.__name__)