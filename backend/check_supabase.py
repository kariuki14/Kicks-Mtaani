import os
import psycopg2

conn = psycopg2.connect(os.environ["DATABASE_URL"])
print("Connected to host:", conn.info.host)

cur = conn.cursor()
cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
print("Tables:", cur.fetchall())

try:
    cur.execute("SELECT version_num FROM alembic_version")
    print("Alembic version:", cur.fetchall())
except Exception as e:
    print("No alembic_version table:", type(e).__name__)

conn.close()