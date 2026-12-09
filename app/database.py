
import psycopg

DATABASE_URL = (
    "postgresql://root@localhost:26257/bank?sslmode=disable"
)

def get_connection():
    return psycopg.connect(DATABASE_URL)
