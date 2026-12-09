"""Small builders shared by the database tests."""


def col(source, meaning, typ="text", empty=False, pid=False, **extra):
    return {"source_name": source, "meaning": meaning, "type": typ, "can_be_empty": empty, "part_of_id": pid, "confidence": 0.9, **extra}


def check(result, name, column=None):
    for c in result["checks"]:
        if c["check"] == name and c["column"] == column:
            return c
    raise AssertionError(f"no {name} check for {column}: {[(c['check'], c['column']) for c in result['checks']]}")
