"""Empty the test database so a test run starts from nothing. Refuses anything that is not clearly a test database."""
import os
import sys

import psycopg
from psycopg.conninfo import conninfo_to_dict

url = os.environ.get("TEST_DATABASE_URL")
if not url:
    sys.exit("Set TEST_DATABASE_URL, for example postgresql://schoolsync:schoolsync@localhost:5432/schoolsync_test")
name = conninfo_to_dict(url).get("dbname", "")
if "test" not in name or url == os.environ.get("DATABASE_URL"):
    sys.exit(f"Refusing to reset {name!r}: TEST_DATABASE_URL must name a database with 'test' in its name "
             "and differ from DATABASE_URL.")
with psycopg.connect(url, autocommit=True) as conn:
    conn.execute("DROP SCHEMA public CASCADE")
    conn.execute("CREATE SCHEMA public")
print(f"reset {name}")
