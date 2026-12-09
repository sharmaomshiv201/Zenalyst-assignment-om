"""The SQL that checks and builds run must agree with the reference rules on every awkward value."""
import datetime as dt
import random
from decimal import Decimal

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from schoolsync import rules, sqlcast
from schoolsync.rules import Column

FIXED = [
    "12", "-12", "+7", "0078", "0", "-0", "12.5", ".5", "5.", "78.5", "-.5", "abc", "1,000", "1e3", "", " ", "  7  ",
    " 7 ", "1234567890123456789", "123456789012345678", "000000000000000000000012", "1" * 61,
    "Y", "yes", "TRUE", "t", "1", "N", "No", "false", "F", "0", "maybe", "2", "True ",
    "05/07/2026", "05-07-2026", "2026-07-05", "05-Jul-2026", "05-JUL-2026", "05-jul-2026", "05-July-2026",
    "29/02/2024", "29/02/2023", "29/02/2000", "29/02/1900", "31/04/2026", "00/01/2026", "01/13/2026", "5/7/2026",
    "0000-01-01", "9999-12-31", "31-Dec-9999", "31-Foo-2026", "32/01/2026", "AB", "n/a", "١٢",
]


def fuzz_values():
    rnd = random.Random(7)
    out = []
    for _ in range(400):
        d, m, y = rnd.randint(0, 33), rnd.randint(0, 14), rnd.choice([1900, 2000, 2023, 2024, 2026, 1, 9999, 10000])
        sep = rnd.choice("/-")
        out.append(f"{d:02d}{sep}{m:02d}{sep}{y:04d}")
        out.append(f"{y:04d}-{m:02d}-{d:02d}")
        out.append(f"{d:02d}-{rnd.choice(rules.MONTHS + ('Foo', 'JUL', 'Sept'))}-{y:04d}")
        out.append("".join(rnd.choice("0123456789+-. ,YyNn") for _ in range(rnd.randint(1, 8))))
    return out


COLUMNS = ([Column("v", "other", t, True, False) for t in ("text", "integer", "decimal", "boolean")]
           + [Column("v", "date", "date", True, False, fmt) for fmt in rules.DATE_FORMATS])


def test_sql_casts_agree_with_the_rules(db_url):
    values = FIXED + fuzz_values()
    tenant = "parity_tenant"
    with psycopg.connect(db_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("DELETE FROM raw_records WHERE tenant_id = %s", (tenant,))
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
                            "VALUES (%s, 'p', 'f.csv', %s, %s)", [(tenant, i, Jsonb({"v": v})) for i, v in enumerate(values)])
        stage = sqlcast.stage_sql(COLUMNS, tenant, "p")
        rows = conn.execute(f"SELECT * FROM ({stage.text}) s ORDER BY source_row", stage.params).fetchall()
    assert len(rows) == len(values)

    mismatches = []
    for row, raw in zip(rows, values):
        for i, c in enumerate(COLUMNS):
            expected_empty = rules.is_empty(raw)
            if row[f"e{i}"] != expected_empty:
                mismatches.append((raw, c.type, c.format, "empty", row[f"e{i}"], expected_empty))
                continue
            if expected_empty:
                assert row[f"v{i}"] is None
                continue
            ok, value = rules.cast_value(raw, c.type, c.format)
            got = row[f"v{i}"]
            if not ok:
                if got is not None:
                    mismatches.append((raw, c.type, c.format, "should not convert", got))
                continue
            if c.type == "decimal":
                value, got = Decimal(value), (None if got is None else Decimal(got))
            if got != value:
                mismatches.append((raw, c.type, c.format, "value", got, value))
    assert not mismatches, mismatches[:10]


def test_sql_swap_check_agrees_with_the_rules(db_url):
    values = [v for v in FIXED + fuzz_values() if "/" in v or v.count("-") == 2]
    tenant = "parity_tenant_swap"
    cols = [Column("v", "date", "date", True, False, f) for f in ("DD/MM/YYYY", "MM/DD/YYYY", "DD-MM-YYYY", "MM-DD-YYYY")]
    with psycopg.connect(db_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("DELETE FROM raw_records WHERE tenant_id = %s", (tenant,))
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
                            "VALUES (%s, 'p', 'f.csv', %s, %s)", [(tenant, i, Jsonb({"v": v})) for i, v in enumerate(values)])
        stage = sqlcast.stage_sql(cols, tenant, "p")
        for i, c in enumerate(cols):
            q = (f"SELECT source_row, (v{i} IS NOT NULL AND {sqlcast.swapped_valid_expr(c, f't{i}')}) AS amb "
                 f"FROM ({stage.text}) s ORDER BY source_row")
            got = [r["amb"] for r in conn.execute(q, stage.params).fetchall()]
            want = [rules.date_is_ambiguous(rules.trim(v), c.format) for v in values]
            assert got == want, [(v, g, w) for v, g, w in zip(values, got, want) if g != w][:5]
