import importlib.util
import io
import json
import os
import pathlib
import random
import sqlite3
import subprocess
import sys

import pytest

SCRIPT = (pathlib.Path(__file__).resolve().parents[1]
          / "skills" / "data-transform" / "scripts" / "transform.py")
spec = importlib.util.spec_from_file_location("transform", SCRIPT)
t = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t)

NULLS = frozenset(t._DEFAULT_NULLS.split(","))


def run(*args, stdin=None):
    return subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin,
                          capture_output=True, text=True, encoding="utf-8")


def strict_json(text):
    """json.loads that rejects NaN / Infinity, which are not valid JSON."""
    def bad(const):
        raise ValueError(f"invalid JSON constant {const}")
    return json.loads(text, parse_constant=bad)


# ── type inference ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw, expected", [
    ("42", 42), ("-7", -7), ("+5", 5), ("0", 0),
    ("41.5", 41.5), ("1e5", 100000.0), ("2.5E-3", 0.0025), (".5", 0.5),
    ("true", True), ("Yes", True), ("off", False),
    ("", None), ("N/A", None), ("null", None),
])
def test_infer_typed_values(raw, expected):
    got = t._infer(raw, NULLS)
    assert got == expected and type(got) is type(expected)


@pytest.mark.parametrize("raw", [
    "01234",      # ZIP code / ID: must not become 1234 or 1234.0
    "007", "007.5", "00",
    "1_000", "12_34",   # Python's float() would accept underscores
    "nan", "inf", "-inf", "Infinity",   # not valid JSON numbers
    "٣",          # non-ASCII digit
    "1e", "1.2.3", "--5", "12abc", "+",
])
def test_infer_keeps_ambiguous_values_as_text(raw):
    assert t._infer(raw, NULLS) == raw


def test_csv_to_json_is_valid_json_and_keeps_ids(tmp_path):
    f = tmp_path / "z.csv"
    f.write_text("zip,code,x,y\n01234,1_000,nan,Infinity\n", encoding="utf-8")
    r = run(str(f), "--to", "json")
    assert r.returncode == 0, r.stderr
    assert strict_json(r.stdout) == [{"zip": "01234", "code": "1_000", "x": "nan", "y": "Infinity"}]


def test_csv_types_are_decided_per_column(tmp_path):
    # A ZIP column with 01067 and 80331 must not come out as one string and one number.
    f = tmp_path / "c.csv"
    f.write_text("zip,answer,score,flag,note\n"
                 "01067,yes,4,true,\n"
                 "80331,maybe,4.5,false,N/A\n"
                 ",no,,,\n", encoding="utf-8")
    r = run(str(f), "--to", "json")
    assert r.returncode == 0, r.stderr
    assert strict_json(r.stdout) == [
        {"zip": "01067", "answer": "yes", "score": 4, "flag": True, "note": None},
        {"zip": "80331", "answer": "maybe", "score": 4.5, "flag": False, "note": None},
        {"zip": None, "answer": "no", "score": None, "flag": None, "note": None},
    ]


def test_infer_columns_keeps_raw_text_only_for_mixed_columns():
    rows = [{"a": "1", "b": "x", "c": "1"}, {"a": "2", "b": "7", "c": "on"}]
    assert t.infer_columns(rows, NULLS) == [
        {"a": 1, "b": "x", "c": "1"}, {"a": 2, "b": "7", "c": "on"}]


def test_stream_still_types_each_value_alone(tmp_path):
    f = tmp_path / "s.csv"
    f.write_text("zip\n01067\n80331\n", encoding="utf-8")
    r = run(str(f), "--to", "ndjson", "--stream")
    assert r.returncode == 0, r.stderr
    assert [json.loads(line) for line in r.stdout.splitlines()] == [{"zip": "01067"}, {"zip": 80331}]


# ── explode / flatten ──────────────────────────────────────────────────────

def test_explode_top_level_dict_items():
    rows = [{"id": 1, "items": [{"sku": "a"}, {"sku": "b"}]}]
    assert list(t.explode(iter(rows), "items")) == [
        {"id": 1, "items__sku": "a"}, {"id": 1, "items__sku": "b"}]


def test_explode_top_level_scalars():
    assert list(t.explode(iter([{"id": 1, "tags": ["x", "y"]}]), "tags")) == [
        {"id": 1, "tags": "x"}, {"id": 1, "tags": "y"}]


def test_explode_empty_array_keeps_the_row():
    assert list(t.explode(iter([{"id": 1, "tags": []}]), "tags")) == [{"id": 1, "tags": None}]


def test_explode_nested_path_with_separator_or_dot():
    row = {"id": 1, "user": {"name": "A", "tags": ["x", "y"]}}
    for field in ("user__tags", "user.tags"):
        out = list(t.explode(iter([row]), field))
        assert [r["user"]["tags"] for r in out] == ["x", "y"]
        assert all(r["user"]["name"] == "A" and r["id"] == 1 for r in out)
    assert row["user"]["tags"] == ["x", "y"]        # input rows are not mutated


def test_explode_unknown_field_passes_rows_through():
    rows = [{"id": 1}]
    assert list(t.explode(iter(rows), "nope")) == rows


def test_flatten_and_explode_work_together_on_the_command_line(tmp_path):
    f = tmp_path / "n.json"
    f.write_text(json.dumps([{"id": 1, "user": {"name": "Anna", "tags": ["a", "b"]}}]), encoding="utf-8")
    r = run(str(f), "--to", "csv", "--flatten", "--explode", "user__tags")
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == ["id,user__name,user__tags", "1,Anna,a", "1,Anna,b"]


def test_flatten_stringifies_remaining_arrays():
    assert t.flatten({"a": {"b": [1, 2]}, "c": 1}) == {"a__b": "[1, 2]", "c": 1}


# ── writers ────────────────────────────────────────────────────────────────

def test_csv_booleans_are_lowercase_like_all_other_writers():
    out = t.write_csv([{"ok": True, "no": False, "n": None, "obj": {"a": 1}}])
    assert out.splitlines() == ["ok,no,n,obj", 'true,false,,"{""a"": 1}"']


def test_toml_is_valid_for_nested_values_and_awkward_strings():
    tomllib = pytest.importorskip("tomllib")
    rows = [{
        "id": 1,
        "user": {"name": "Anna", "tags": ["a", "b"], "gone": None},
        "note": 'line1\nline2 "quoted" back\\slash\ttab',
        "ok": True, "ratio": 0.5, "none": None,
        'key "with" quotes': "x",
    }]
    doc = tomllib.loads(t.write_toml(rows))
    rec = doc["record"][0]
    assert rec["user"] == {"name": "Anna", "tags": ["a", "b"]}
    assert rec["note"] == rows[0]["note"]
    assert rec["ok"] is True and rec["ratio"] == 0.5 and "none" not in rec
    assert rec['key "with" quotes'] == "x"


def test_toml_special_floats():
    tomllib = pytest.importorskip("tomllib")
    doc = tomllib.loads(t.write_toml([{"a": float("inf"), "b": float("-inf")}]))
    assert doc["record"][0]["a"] == float("inf") and doc["record"][0]["b"] == float("-inf")


def test_sql_escapes_quotes_and_picks_types():
    out = t.write_sql([{"id": 1, "name": "O'Brien", "score": 2.5, "ok": True, "d": "2024-01-31"}],
                      table="users", dialect="postgres")
    assert 'CREATE TABLE IF NOT EXISTS "users"' in out
    assert '"id" INTEGER' in out and '"score" DOUBLE PRECISION' in out
    assert '"ok" BOOLEAN' in out and '"d" DATE' in out
    assert "'O''Brien'" in out


def _insert_values(sql):
    """The value tuples of the first INSERT, one string per row."""
    body = sql.split("VALUES\n", 1)[1].split(";", 1)[0]
    return [line.strip().rstrip(",") for line in body.splitlines()]


def test_sql_postgres_booleans_are_boolean_literals():
    # PostgreSQL has no implicit integer -> boolean cast: 1/0 in a BOOLEAN column fails with
    # 'column "ok" is of type boolean but expression is of type integer'.
    out = t.write_sql([{"ok": True}, {"ok": False}], dialect="postgres")
    assert '"ok" BOOLEAN' in out
    assert _insert_values(out) == ["(TRUE)", "(FALSE)"]
    for dialect in ("sqlite", "mysql"):
        assert _insert_values(t.write_sql([{"ok": True}, {"ok": False}],
                                          dialect=dialect)) == ["(1)", "(0)"]


def test_sql_values_match_their_column_type():
    rows = [{"zip": "01067", "n": True, "d": "2024-01-31", "j": {"a": 1}},
            {"zip": 80331, "n": 2, "d": 5, "j": [1, "x"]}]
    out = t.write_sql(rows, dialect="postgres")
    # A number in a TEXT column is written as text, a boolean in an INTEGER column as 1/0,
    # a date column that also holds numbers becomes TEXT, nested values are JSON.
    assert '"zip" TEXT' in out and '"n" INTEGER' in out
    assert '"d" TEXT' in out and '"j" TEXT' in out
    assert _insert_values(out) == ["""('01067', 1, '2024-01-31', '{"a": 1}')""",
                                   """('80331', 2, '5', '[1, "x"]')"""]


def test_sql_output_loads_into_sqlite():
    rows = [{"id": 1, "zip": "01067", "ok": True, "d": "2024-01-31", "j": {"a": "it's"}},
            {"id": 2, "zip": 80331, "ok": False, "d": None, "j": None}]
    con = sqlite3.connect(":memory:")
    con.executescript(t.write_sql(rows, table="t"))
    got = con.execute('SELECT id, zip, typeof(zip), ok, d, j FROM "t" ORDER BY id').fetchall()
    assert got == [(1, "01067", "text", 1, "2024-01-31", '{"a": "it\'s"}'),
                   (2, "80331", "text", 0, None, None)]


def test_sql_mysql_quoting_and_batching():
    rows = [{"a": i} for i in range(5)]
    out = t.write_sql(rows, table="t", dialect="mysql", batch=2)
    assert "`t`" in out and out.count("INSERT INTO") == 3


def test_markdown_escapes_pipes_and_newlines():
    out = t.write_markdown([{"a": "x|y", "b": "l1\nl2", "c": None, "d": True}])
    assert out.splitlines()[2] == "| x\\|y | l1 l2 |  | true |"


def test_markdown_escapes_pipes_in_headers_and_nested_values():
    # An unescaped pipe adds a column: GitHub then shows no table (header) or cuts the row (cell).
    out = t.write_markdown([{"a|b": 1, "c": {"x": "y|z"}}]).splitlines()
    assert out[0] == "| a\\|b | c |"
    assert out[2] == '| 1 | {"x": "y\\|z"} |'


def test_yaml_fallback_quotes_risky_strings(monkeypatch):
    monkeypatch.setattr(t, "_HAS_YAML", False)
    out = t.write_yaml([{"a": "x: y", "b": True, "c": None, "d": "plain"}])
    assert '  a: "x: y"' in out and "  b: true" in out and "  c: null" in out and "  d: plain" in out


def test_yaml_roundtrip_with_pyyaml():
    yaml = pytest.importorskip("yaml")
    rows = [{"id": 1, "n": {"a": [1, 2]}, "s": "x: y"}]
    assert yaml.safe_load(t.write_yaml(rows)) == rows


# ── command line ───────────────────────────────────────────────────────────

def test_stdin_ndjson_to_csv():
    r = run("--from", "ndjson", "--to", "csv", stdin='{"a":1,"b":"x"}\n{"a":2,"b":"y"}\n')
    assert r.stdout.splitlines() == ["a,b", "1,x", "2,y"]


def _run_bytes(data, *args):
    # Without PYTHONIOENCODING / PYTHONUTF8, so that Windows shows its real default.
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
    return subprocess.run([sys.executable, str(SCRIPT), *args], input=data, capture_output=True, env=env)


@pytest.mark.parametrize("data, extra", [
    ("city\nZürich – 東京\n".encode("utf-8"), []),
    ("city\nZürich – 東京\n".encode("utf-8-sig"), []),            # BOM is no part of the name
    ("city\nZürich – 東京\n".encode("utf-16"), ["--encoding", "utf-16"]),
])
def test_stdin_is_decoded_like_a_file(data, extra):
    res = _run_bytes(data, "--to", "json", *extra)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout.decode("utf-8")) == [{"city": "Zürich – 東京"}]


def test_stdin_in_another_encoding_is_refused_with_a_hint():
    data = "city\nZürich\n".encode("cp1252")
    res = _run_bytes(data, "--to", "json")
    assert res.returncode != 0 and res.stdout == b""
    assert b"--encoding" in res.stderr and b"Traceback" not in res.stderr
    assert json.loads(_run_bytes(data, "--to", "json", "--encoding", "cp1252").stdout.decode("utf-8")) == [
        {"city": "Zürich"}]


def test_stream_output_matches_normal_output(tmp_path):
    f = tmp_path / "d.csv"
    f.write_text("id,name\n1,Anna\n2,\"Bob, Jr.\"\n", encoding="utf-8")
    for fmt in ("csv", "ndjson"):
        normal = run(str(f), "--to", fmt)
        streamed = run(str(f), "--to", fmt, "--stream")
        assert streamed.returncode == 0, streamed.stderr
        assert streamed.stdout.strip() == normal.stdout.strip()


def test_stream_warns_when_later_rows_have_new_columns():
    data = '{"a":1}\n{"a":2,"b":3}\n'
    streamed = run("--from", "ndjson", "--to", "csv", "--stream", stdin=data)
    assert streamed.stdout.splitlines() == ["a", "1", "2"]
    assert "dropped: b" in streamed.stderr
    assert run("--from", "ndjson", "--to", "csv", stdin=data).stdout.splitlines()[0] == "a,b"


def test_output_file_option(tmp_path):
    f = tmp_path / "d.csv"
    f.write_text("id\n1\n", encoding="utf-8")
    out = tmp_path / "o.json"
    r = run(str(f), "--to", "json", "-o", str(out))
    assert r.returncode == 0 and strict_json(out.read_text(encoding="utf-8")) == [{"id": 1}]


def test_infer_schema_script_runs(tmp_path):
    f = tmp_path / "d.csv"
    f.write_text("id,name,joined\n1,Anna,2024-01-05\n2,Bob,2024-02-10\n", encoding="utf-8")
    schema = SCRIPT.with_name("infer_schema.py")
    r = subprocess.run([sys.executable, str(schema), str(f), "--output", "summary"],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    assert "joined" in r.stdout


def test_infer_schema_agrees_with_transform_on_ids(tmp_path):
    f = tmp_path / "d.csv"
    f.write_text("zip,qty,price\n01234,5,1.5\n04711,7,2\n", encoding="utf-8")
    schema = SCRIPT.with_name("infer_schema.py")
    r = subprocess.run([sys.executable, str(schema), str(f), "--output", "sql", "--table", "t"],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    assert '"zip" TEXT' in r.stdout or "zip TEXT" in r.stdout or "`zip` TEXT" in r.stdout
    assert "qty INTEGER" in r.stdout.replace('"', "").replace("`", "")


def test_infer_schema_agrees_with_transform_on_dates(tmp_path):
    # iso: ISO dates; us: other date spelling (text, see below); mixed: a date column that
    # also holds a number; bad: ISO spelling but no calendar day.
    f = tmp_path / "d.csv"
    f.write_text("iso,us,mixed,bad\n2024-01-31,01/31/2024,2024-01-31,2024-02-28\n"
                 ",02/28/2024,5,2024-02-30\n", encoding="utf-8")
    schema = SCRIPT.with_name("infer_schema.py")

    def schema_out(fmt):
        r = subprocess.run([sys.executable, str(schema), str(f), "--output", fmt],
                           capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 0, r.stderr
        return r.stdout

    ddl = schema_out("sql").replace('"', "")
    sql = run(str(f), "--to", "sql", "--dialect", "postgres").stdout.replace('"', "")
    for col, typ in (("iso", "DATE"), ("us", "TEXT"), ("mixed", "TEXT"), ("bad", "TEXT")):
        assert f"{col} {typ}" in ddl and f"{col} {typ}" in sql
    props = json.loads(schema_out("json-schema"))["properties"]
    assert props["iso"]["type"] == ["string", "null"] and props["iso"]["format"] == "date"
    for col in ("us", "mixed", "bad"):
        assert "format" not in props[col]


def test_sql_date_columns_hold_only_iso_calendar_days():
    # MySQL rejects 01/31/2024 in a DATE column (it wants year first), PostgreSQL reads
    # 01/02/2024 as January or February depending on DateStyle, and 2024-02-30 is no day at
    # all: such columns are TEXT, with the value kept as written.
    for value in ("01/31/2024", "01-31-2024", "2024/01/31", "2024-02-30", "2023-13-01",
                  "٢٠٢٤-٠١-٣١"):
        for dialect in ("mysql", "postgres"):
            out = t.write_sql([{"d": value}], dialect=dialect)
            assert "d` TEXT" in out or '"d" TEXT' in out, (value, dialect)
            assert _insert_values(out) == [f"('{value}')"]
    out = t.write_sql([{"d": "2024-02-29"}, {"d": "1999-12-31"}], dialect="mysql")
    assert "`d` DATE" in out


def test_json_schema_enums_match_the_data_they_came_from(tmp_path):
    rows = [{"n": 1, "b": True, "s": "x"}, {"n": 2, "b": False, "s": None}]
    f = tmp_path / "d.ndjson"
    f.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    schema = SCRIPT.with_name("infer_schema.py")
    r = subprocess.run([sys.executable, str(schema), str(f)],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    props = json.loads(r.stdout)["properties"]
    assert props["n"]["enum"] == [1, 2]
    assert props["b"]["enum"] == [False, True]
    assert props["s"]["enum"] == ["x", None]
    for row in rows:
        for col, value in row.items():
            assert value in props[col]["enum"], (col, value)


_JSON_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
               "null": type(None)}


def _fits(value, types):
    """Does a JSON value match a JSON Schema "type" (one name or a list)?"""
    names = [types] if isinstance(types, str) else types
    for name in names:
        if isinstance(value, bool) and name in ("integer", "number"):
            continue  # true is no integer in JSON Schema, although Python says so
        if isinstance(value, _JSON_TYPES[name]):
            return True
    return False


def test_json_input_keeps_its_types_in_the_schema(tmp_path):
    # In JSON, "5" and "yes" are strings (transform.py leaves them so), and a column with true
    # and 5 needs both types: JSON Schema "integer" rejects true.
    rows = [{"a": True, "zip": "01067", "word": "yes", "n": "5", "d": "2024-01-31"},
            {"a": 5, "zip": "80331", "word": "no", "n": None, "d": "2024-02-01"}]
    f = tmp_path / "d.json"
    f.write_text(json.dumps(rows), encoding="utf-8")
    schema = SCRIPT.with_name("infer_schema.py")

    def schema_out(fmt):
        r = subprocess.run([sys.executable, str(schema), str(f), "--output", fmt],
                           capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 0, r.stderr
        return r.stdout

    props = json.loads(schema_out("json-schema"))["properties"]
    for row in rows:
        for col, value in row.items():
            assert _fits(value, props[col]["type"]), (col, value, props[col]["type"])
    assert props["d"]["format"] == "date"
    ddl = schema_out("sql").replace('"', "")
    sql = run(str(f), "--to", "sql", "--dialect", "postgres").stdout.replace('"', "")
    for col, typ in (("a", "INTEGER"), ("zip", "TEXT"), ("word", "TEXT"), ("n", "TEXT"),
                     ("d", "DATE")):
        assert f"{col} {typ}" in ddl and f"{col} {typ}" in sql, col


def test_csv_column_with_booleans_and_numbers_is_text_in_both_scripts(tmp_path):
    # transform.py keeps "yes" and "5" as strings (different kinds in one column); the schema
    # said integer, so the converted rows failed it and its CREATE TABLE disagreed.
    f = tmp_path / "d.csv"
    f.write_text("a,c,n\nyes,no,1\n5,2.5,2\n,,3\n", encoding="utf-8")
    schema = SCRIPT.with_name("infer_schema.py")

    def schema_out(fmt):
        r = subprocess.run([sys.executable, str(schema), str(f), "--output", fmt],
                           capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 0, r.stderr
        return r.stdout

    props = json.loads(schema_out("json-schema"))["properties"]
    converted = json.loads(run(str(f), "--to", "json").stdout)
    assert converted[0] == {"a": "yes", "c": "no", "n": 1}
    for row in converted:
        for col, value in row.items():
            assert _fits(value, props[col]["type"]), (col, value, props[col]["type"])
            if "enum" in props[col]:
                assert value in props[col]["enum"], (col, value)
    ddl = schema_out("sql").replace('"', "")
    sql = run(str(f), "--to", "sql").stdout.replace('"', "")
    for col, typ in (("a", "TEXT"), ("c", "TEXT"), ("n", "INTEGER")):
        assert f"{col} {typ}" in ddl and f"{col} {typ}" in sql, col


# ── TOML input ─────────────────────────────────────────────────────────────

def needs_toml():
    if t._toml is None:
        pytest.skip("no TOML parser: Python < 3.11 without tomli")


def toml_rows(text):
    needs_toml()
    return list(t.read_toml(io.StringIO(text)))


def test_toml_output_reads_back_as_the_same_rows():
    rows = [{"id": 1, "zip": "01067", "ok": True, "r": 0.5, 'k "q"': "a\\b\n\tc",
             "user": {"tags": ["a", "b"], "n": {"x": 1}}},
            {"id": 2, "zip": "80331"}]
    assert toml_rows(t.write_toml(rows)) == rows


def test_toml_document_with_more_than_one_table_array_is_one_row():
    # Picking [[server]] here would drop the title without a word.
    text = 'title = "x"\n[[server]]\nip = "a"\n[[server]]\nip = "b"\n'
    assert toml_rows(text) == [{"title": "x", "server": [{"ip": "a"}, {"ip": "b"}]}]
    # Two table arrays, the first one first in the file: the second must not disappear.
    assert toml_rows('[[a]]\nx = 1\n[[b]]\ny = 2\n') == [{"a": [{"x": 1}], "b": [{"y": 2}]}]
    assert toml_rows("a = [1, 2]\n") == [{"a": [1, 2]}]
    assert toml_rows("a = []\n") == [{"a": []}]
    assert toml_rows("# nothing\n") == []


def test_toml_config_with_explode_gives_one_row_per_table(tmp_path):
    needs_toml()
    f = tmp_path / "c.toml"
    f.write_text('title = "x"\n[[server]]\nip = "a"\n[[server]]\nip = "b"\n', encoding="utf-8")
    res = run(str(f), "--to", "csv", "--explode", "server")
    assert res.stdout.splitlines() == ["title,server__ip", "x,a", "x,b"]


def test_toml_dates_and_special_floats_are_valid_json_and_sql(tmp_path):
    needs_toml()
    f = tmp_path / "d.toml"
    f.write_text("[[r]]\nd = 2024-01-31\nat = 2024-01-31T10:00:00Z\nt = 07:30:00\n"
                 "n = nan\ni = [inf, -inf, 1.5]\n", encoding="utf-8")
    res = run(str(f), "--to", "json")
    assert strict_json(res.stdout) == [{"d": "2024-01-31", "at": "2024-01-31T10:00:00+00:00",
                                        "t": "07:30:00", "n": "nan", "i": ["inf", "-inf", 1.5]}]
    assert '"d" DATE' in run(str(f), "--to", "sql", "--dialect", "postgres").stdout


def test_toml_strings_are_not_parsed_like_csv_cells():
    assert toml_rows('zip = "5"\nanswer = "yes"\nnone = "N/A"\n') == [
        {"zip": "5", "answer": "yes", "none": "N/A"}]


def test_invalid_toml_is_an_error_message_not_a_traceback():
    needs_toml()
    res = run("--from", "toml", "--to", "json", stdin="a = \n")
    assert res.returncode != 0 and res.stdout == ""
    assert "Not valid TOML" in res.stderr and "line 1" in res.stderr
    assert "Traceback" not in res.stderr


def test_toml_without_a_parser_says_what_to_install(monkeypatch):
    monkeypatch.setattr(t, "_toml", None)
    with pytest.raises(SystemExit, match="pip install tomli"):
        list(t.read_toml(io.StringIO("a = 1")))


def test_infer_schema_reads_toml_like_transform(tmp_path):
    needs_toml()
    f = tmp_path / "d.toml"
    f.write_text('[[r]]\nid = 1\nzip = "5"\nd = 2024-01-31\n[[r]]\nid = 2\nzip = "6"\nd = 2024-02-01\n',
                 encoding="utf-8")
    ddl = subprocess.run([sys.executable, str(SCRIPT.with_name("infer_schema.py")), str(f), "--output", "sql"],
                         capture_output=True, text=True, encoding="utf-8")
    assert ddl.returncode == 0, ddl.stderr
    sql = run(str(f), "--to", "sql", "--dialect", "postgres").stdout
    for col in ('"id" INTEGER', '"zip" TEXT', '"d" DATE'):
        assert col in ddl.stdout and col in sql


# ── Markdown input ─────────────────────────────────────────────────────────

def md_rows(text, **kw):
    return list(t.read_markdown(io.StringIO(text), **kw))


def test_markdown_output_reads_back_as_the_same_rows(tmp_path):
    rows = [{"a|b": 1, "path": "C:\\dir\\", "s": "x|y", "zip": "01067", "ok": True, "j": '{"k": "p|q"}'},
            {"a|b": 2, "path": "a\\|b", "s": None, "zip": "80331", "ok": False, "j": "-x"}]
    f = tmp_path / "d.md"
    f.write_text(t.write_markdown(rows), encoding="utf-8")
    res = run(str(f), "--to", "json")
    assert res.returncode == 0 and res.stderr == ""
    assert strict_json(res.stdout) == rows


@pytest.mark.parametrize("text", [
    "|a|b|\n|-|-|\n|1|2|\n",
    "a | b\n--- | ---\n1 | 2\n",                          # no outer pipes
    "| a | b |\r\n| :--- | ---: |\r\n| 1 | 2 |\r\n",      # alignment, CRLF
    "   - item\n\n     | a | b |\n     |:-:|---|\n     | 1 | 2 |",   # indented in a list, no last newline
    "# Title\nText with a | pipe\n\n---\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\nMore | text\n",
    "| a | b |\n|---|---|\n| 1 | 2 |\n## Next heading\n",
    "| a | b |\n|---|---|\n| 1 | 2 |\n</details>\n",
    "Here you go:\n```markdown\n| a | b |\n|---|---|\n| 1 | 2 |\n```\nDone.\n",
    "```inline``` code\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```\n| old | x |\n|---|---|\n| 8 | 9 |\n```\n",
    "```\n| old | x |\n|---|---|\n| 8 | 9 |\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n",
])
def test_markdown_table_is_found_in_its_surroundings(text):
    assert md_rows(text) == [{"a": "1", "b": "2"}]


def test_markdown_cells_keep_their_formatting():
    assert md_rows("| a |\n|---|\n| **b** [x](http://e.org) `c\\|d` \\* |\n") == [
        {"a": r"**b** [x](http://e.org) `c|d` \*"}]


def test_markdown_row_that_starts_with_a_dash_or_inline_html_is_a_row():
    # With an outer pipe "| - | 1 |" is no list item; <b> is no block and does not end the table.
    assert md_rows("| a | b |\n|---|---|\n| - | 1 |\n<b>x</b> | 2\n") == [
        {"a": "-", "b": "1"}, {"a": "<b>x</b>", "b": "2"}]


def test_markdown_empty_and_repeated_headers_keep_every_column():
    assert md_rows("|  | n | n | n_2 | n |\n|---|---|---|---|---|\n| r | 1 | 2 | 3 | 4 |\n") == [
        {"col0": "r", "n": "1", "n_3": "2", "n_2": "3", "n_4": "4"}]


def test_markdown_short_and_long_rows(capsys):
    assert md_rows("| a | b |\n|---|---|\n| 1 |\n| 1 | 2 | lost |\n| 1 | 2 | |\n") == [
        {"a": "1", "b": ""}, {"a": "1", "b": "2"}, {"a": "1", "b": "2"}]
    err = capsys.readouterr().err
    assert err.count("warning") == 1 and "line 4" in err and "lost" in err


def test_markdown_with_several_tables_warns_and_lets_you_choose(tmp_path):
    f = tmp_path / "d.md"
    f.write_text("| a |\n|---|\n| 1 |\n\n| b |\n|---|\n| 2 |\n", encoding="utf-8")
    first = run(str(f), "--to", "json")
    assert strict_json(first.stdout) == [{"a": 1}]
    assert "2 tables" in first.stderr and "--md-table" in first.stderr
    for n, want in (("1", {"a": 1}), ("2", {"b": 2})):
        res = run(str(f), "--to", "json", "--md-table", n)
        assert strict_json(res.stdout) == [want] and res.stderr == ""
    for n in ("0", "3"):
        res = run(str(f), "--to", "json", "--md-table", n)
        assert res.returncode != 0 and "2 table(s)" in res.stderr


@pytest.mark.parametrize("text", ["", "just text\n", "Heading\n---\n", "| a | b |\n|---|\n| 1 | 2 |\n"])
def test_markdown_without_a_table_is_refused(text):
    res = run("--from", "md", "--to", "json", stdin=text)
    assert res.returncode != 0 and res.stdout == ""
    assert "No Markdown table found" in res.stderr


def test_markdown_types_like_csv_in_both_scripts(tmp_path):
    f = tmp_path / "d.md"
    f.write_text("| id | zip | d | s |\n|---:|---|---|---|\n| 1 | 01067 | 2024-01-31 | N/A |\n"
                 "| 2 | 80331 | 2024-02-01 | 1.5 |\n", encoding="utf-8")
    assert strict_json(run(str(f), "--to", "json").stdout)[0] == {
        "id": 1, "zip": "01067", "d": "2024-01-31", "s": None}
    assert strict_json(run(str(f), "--to", "json", "--no-infer").stdout)[0]["id"] == "1"
    ddl = subprocess.run([sys.executable, str(SCRIPT.with_name("infer_schema.py")), str(f), "--output", "sql"],
                         capture_output=True, text=True, encoding="utf-8")
    assert ddl.returncode == 0, ddl.stderr
    sql = run(str(f), "--to", "sql", "--dialect", "postgres").stdout
    for col in ('"id" INTEGER', '"zip" TEXT', '"d" DATE'):
        assert col in ddl.stdout and col in sql
    assert '"s" REAL' in ddl.stdout and '"s" DOUBLE PRECISION' in sql


# ── --where, --sort, --select, --rename ────────────────────────────────────

ORDERS = ("id,city,zip,total,paid,date\n"
          "1,Wien,01067,120.5,true,2024-03-01\n"
          "2,graz,80331,80,false,2024-01-15\n"
          "3,Linz,10115,,true,2023-12-31\n"
          "4,Wien,99999,300,true,2024-05-01\n"
          "5,,20095,9,false,2024-02-01\n")


def ids(*args, stdin=ORDERS):
    """The ids of the rows that come out, in order."""
    r = run("--to", "json", *args, stdin=stdin)
    assert r.returncode == 0, r.stderr
    return [row["id"] for row in strict_json(r.stdout)]


@pytest.mark.parametrize("cond, expected", [
    ("total>=120.5", [1, 4]), ("total > 120.5", [4]), ("total<80", [5]), ("total<=80", [2, 5]),
    ("total=80.0", [2]),              # numbers are compared as numbers, not as text
    ("total!=80", [1, 3, 4, 5]),
    ("total=", [3]), ("total!=", [1, 2, 4, 5]), ("total=N/A", [3]), ('city=""', [5]),
    ("city=Wien", [1, 4]), ("city == Wien", [1, 4]), ("city=wien", []),
    ("city~IE", [1, 4]), ("total~0", [1, 2, 4]),
    ("paid=yes", [1, 3, 4]), ("paid!=true", [2, 5]), ("paid=1", []),
    ("date>=2024-02-01", [1, 4, 5]),
    ("zip=01067", [1]), ('zip>"20095"', [2, 4]),
])
def test_where_keeps_the_matching_rows(cond, expected):
    assert ids("--where", cond) == expected


def test_where_conditions_add_up():
    assert ids("--where", "city=Wien", "--where", "total<200") == [1]


@pytest.mark.parametrize("cond, message", [
    ("zip>50000", "holds text"),      # text against a number: no order that makes sense
    ("total>abc", "cannot compare"), ("paid>0", "cannot compare"),
    ("total", "expected COLUMN OPERATOR VALUE"), ("total>", "needs a value"), ("=5", "expected COLUMN"),
])
def test_where_stops_instead_of_dropping_rows_it_cannot_judge(cond, message):
    r = run("--to", "json", "--where", cond, stdin=ORDERS)
    assert r.returncode != 0 and r.stdout == ""
    assert message in r.stderr


def test_where_on_nested_data_points_to_flatten(tmp_path):
    f = tmp_path / "n.json"
    f.write_text('[{"id": 1, "user": {"city": "Wien"}}, {"id": 2, "user": {"city": "Graz"}}]',
                 encoding="utf-8")
    r = run(str(f), "--to", "json", "--where", "user=Wien")
    assert r.returncode != 0 and "--flatten" in r.stderr
    r = run(str(f), "--to", "json", "--flatten", "--where", "user__city=Wien")
    assert strict_json(r.stdout) == [{"id": 1, "user__city": "Wien"}]


def test_where_empty_or_not_works_on_nested_data():
    rows = '[{"id": 1, "user": {"city": "Wien"}}, {"id": 2, "user": null}, {"id": 3}]'
    assert ids("--from", "json", "--where", "user!=", stdin=rows) == [1]
    assert ids("--from", "json", "--where", "user=", stdin=rows) == [2, 3]


def test_where_reads_json_text_as_text():
    rows = '[{"id": 1, "code": "5"}, {"id": 2, "code": 5}, {"id": 3, "code": "none"}, {"id": 4, "code": null}]'
    args = ("--from", "json")
    assert ids(*args, "--where", "code=5", stdin=rows) == [1, 2]
    assert ids(*args, "--where", 'code="5"', stdin=rows) == [1]
    assert ids(*args, "--where", "code=none", stdin=rows) == [3, 4]
    assert ids(*args, "--where", "code=", stdin=rows) == [4]


def test_where_without_a_match_says_so():
    r = run("--to", "csv", "--where", "total>9999", stdin=ORDERS)
    assert r.returncode == 0 and "no row matches" in r.stderr


@pytest.mark.parametrize("sort, expected", [
    ("total", [5, 2, 1, 4, 3]),       # 9 before 80: numbers, not text; the empty total is last
    ("total:desc", [4, 1, 2, 5, 3]),  # ... in both directions
    ("city", [2, 3, 1, 4, 5]),        # graz before Linz: case does not matter
    ("city,total:desc", [2, 3, 4, 1, 5]),
    ("paid:desc,date:ASC", [3, 1, 4, 2, 5]),
])
def test_sort(sort, expected):
    assert ids("--sort", sort) == expected


def test_sort_keeps_empty_cells_last_without_type_inference():
    assert ids("--no-infer", "--sort", "city")[-1] == "5"


def test_sort_a_column_whose_name_has_a_colon():
    assert ids("--sort", "a:b:desc", stdin="id,a:b\n1,1\n2,2\n") == [2, 1]
    assert ids("--sort", "a:b", stdin="id,a:b\n1,2\n2,1\n") == [2, 1]


def test_sort_mixed_json_values_does_not_crash():
    rows = '[{"id": 1, "v": "b"}, {"id": 2, "v": [1]}, {"id": 3, "v": true}, {"id": 4, "v": 2}, {"id": 5}]'
    assert ids("--from", "json", "--sort", "v", stdin=rows) == [4, 3, 1, 2, 5]


def test_select_and_rename_after_filter_and_sort():
    # The filter and the sort use columns that are not in the output, by their input names.
    r = run("--to", "csv", "--where", "paid=true", "--sort", "date:desc",
            "--select", "total, id", "--rename", "id=order,total=amount", stdin=ORDERS)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "amount,order\n300,4\n120.5,1\n,3\n"


def test_rename_can_swap_two_columns():
    r = run("--to", "csv", "--rename", "a=b,b=a", stdin="a,b\n1,2\n")
    assert r.stdout == "b,a\n1,2\n"


def test_a_name_with_a_comma_goes_in_quotes():
    r = run("--to", "csv", "--select", '"b,c",a', stdin='a,"b,c"\n1,2\n')
    assert r.stdout == '"b,c",a\n2,1\n'


@pytest.mark.parametrize("args, message", [
    (["--select", "id,nope"], "No column named 'nope'"),
    (["--sort", "nope"], "No column named 'nope'"),
    (["--where", "nope=1"], "No column named 'nope'"),
    (["--rename", "nope=x"], "No column named 'nope'"),
    (["--rename", "id=city"], "two columns would be called 'city'"),
    (["--rename", "id=a,id=b"], "twice"),
    (["--rename", "id"], "expected OLD=NEW"),
    (["--select", "id", "--rename", "city=town"], "not in --select"),
    (["--select", "id,,city"], "separated by commas"),
    (["--select", ""], "separated by commas"),
])
def test_wrong_column_options_write_nothing(args, message):
    r = run("--to", "csv", *args, stdin=ORDERS)
    assert r.returncode != 0 and r.stdout == ""
    assert message in r.stderr


def test_select_keeps_its_order_when_rows_have_different_columns():
    rows = '{"b": 1}\n{"a": 2, "b": 3}\n'
    for stream in ([], ["--stream"]):
        r = run("--from", "ndjson", "--to", "csv", "--select", "a,b", *stream, stdin=rows)
        assert r.returncode == 0 and r.stdout == "a,b\n,1\n2,3\n" and r.stderr == ""


def test_options_work_while_streaming_except_sort():
    r = run("--to", "csv", "--stream", "--where", "total>=100", "--select", "id", "--rename", "id=n",
            stdin=ORDERS)
    assert r.returncode == 0 and r.stdout == "n\n1\n4\n"
    r = run("--to", "csv", "--stream", "--sort", "id", stdin=ORDERS)
    assert r.returncode != 0 and r.stdout == "" and "--stream" in r.stderr


def test_rows_that_are_not_objects_are_refused():
    r = run("--from", "json", "--to", "json", "--select", "a", stdin="[1, 2]")
    assert r.returncode != 0 and "named columns" in r.stderr and "Traceback" not in r.stderr


# ── two files: --join, --on, --how ─────────────────────────────────────────

JOIN_ORDERS = "order,customer_id,total\n1,7,120.50\n2,9,80\n3,7,15\n4,12,40\n5,,9.99\n"
JOIN_CUSTOMERS = '[{"id": 7, "name": "Anna"}, {"id": 9, "name": "Ben"}, {"id": 10, "name": "Clara"}]'


def join_files(tmp_path, left, right, *args, names=("a.csv", "b.csv")):
    for name, text in zip(names, (left, right)):
        (tmp_path / name).write_text(text, encoding="utf-8")
    return run(str(tmp_path / names[0]), "--join", str(tmp_path / names[1]), *args)


def test_inner_join_csv_with_json_and_its_report(tmp_path):
    r = join_files(tmp_path, JOIN_ORDERS, JOIN_CUSTOMERS, "--to", "csv", "--on", "customer_id=id",
                   names=("orders.csv", "customers.json"))
    assert r.returncode == 0, r.stderr
    assert r.stdout == "order,customer_id,total,name\n1,7,120.5,Anna\n2,9,80,Ben\n3,7,15,Anna\n"
    assert r.stderr.splitlines() == [
        "join: 3 of 5 rows of orders.csv found a partner in customers.json; 2 left out; "
        "3 rows in the result.",
        "  1 key only in orders.csv: 12",
        "  1 row of orders.csv without a key",
        "  1 key only in customers.json: 10",
    ]


def test_left_join_keeps_every_row_of_the_input_in_order(tmp_path):
    r = join_files(tmp_path, JOIN_ORDERS, JOIN_CUSTOMERS, "--to", "json", "--on", "customer_id=id",
                   "--how", "left", names=("orders.csv", "customers.json"))
    assert [(x["order"], x["name"]) for x in strict_json(r.stdout)] == [
        (1, "Anna"), (2, "Ben"), (3, "Anna"), (4, None), (5, None)]
    assert "2 kept with empty columns; 5 rows in the result" in r.stderr


def test_join_piped_input(tmp_path):
    f = tmp_path / "c.json"
    f.write_text(JOIN_CUSTOMERS, encoding="utf-8")
    r = run("--to", "csv", "--join", str(f), "--on", "customer_id=id", "--select", "order,name",
            stdin=JOIN_ORDERS)
    assert r.stdout == "order,name\n1,Anna\n2,Ben\n3,Anna\n"


@pytest.mark.parametrize("left, right, expected", [
    # Alone, the left column is numbers and the right one text (01067).
    ("k,a\n80331,1\n10115,2\n", "k,b\n01067,x\n80331,y\n", ["80331"]),
    ("k,a\n01067,1\n80331,2\n", "k,b\n80331,y\n", ["80331"]),
    # Alone, NO is false; next to AT it is the country.
    ("k,a\nNO,1\n", "k,b\nNO,x\nAT,y\n", ["NO"]),
    ("k,a\n1,1\n", "k,b\ntrue,x\n", []),
    ("k,a\n5,1\n", "k,b\n5.0,x\n", [5]),
])
def test_key_type_is_decided_over_both_files(tmp_path, left, right, expected):
    r = join_files(tmp_path, left, right, "--to", "json", "--on", "k")
    assert [x["k"] for x in strict_json(r.stdout)] == expected


def test_csv_number_matches_json_text_and_a_float(tmp_path):
    right = '[{"id": "5", "v": "text"}, {"id": 6.0, "v": "float"}]'
    r = join_files(tmp_path, "id\n5\n6\n", right, "--to", "json", "--on", "id",
                   names=("a.csv", "b.json"))
    assert strict_json(r.stdout) == [{"id": "5", "v": "text"}, {"id": "6", "v": "float"}]


def test_no_infer_keeps_text_and_still_matches(tmp_path):
    r = join_files(tmp_path, "id,n\n5,1.50\n,2\n", "id,m\n5,2.50\n,3\n", "--to", "json", "--on", "id",
                   "--no-infer")
    assert strict_json(r.stdout) == [{"id": "5", "n": "1.50", "m": "2.50"}]


def test_empty_keys_never_match_each_other(tmp_path):
    r = join_files(tmp_path, "k,a\n,1\nN/A,2\n3,3\n", "k,b\n,x\n3,y\n", "--to", "json", "--on", "k")
    assert strict_json(r.stdout) == [{"k": 3, "a": 3, "b": "y"}]
    assert "2 rows of a.csv without a key" in r.stderr and "1 row of b.csv without a key" in r.stderr


def test_same_column_name_in_both_files_overwrites_nothing(tmp_path):
    r = join_files(tmp_path, "id,name,name_2\n1,l,m\n", "ref,name,id\n1,r,99\n", "--to", "json",
                   "--on", "id=ref")
    assert strict_json(r.stdout) == [
        {"id": 1, "name": "l", "name_2": "m", "name_3": "r", "id_2": 99}]
    assert "both files have a column 'name'" in r.stderr and "'name_3'" in r.stderr


def test_a_renamed_column_does_not_hit_another_column_of_the_same_file(tmp_path):
    r = join_files(tmp_path, "id,name\n1,l\n", "id,name,name_2\n1,r,s\n", "--to", "json", "--on", "id")
    assert strict_json(r.stdout) == [{"id": 1, "name": "l", "name_3": "r", "name_2": "s"}]


def test_several_partners_give_several_rows_and_are_reported(tmp_path):
    r = join_files(tmp_path, "id\n1\n2\n", "id,v\n1,x\n1,y\n2,z\n", "--to", "csv", "--on", "id")
    assert r.stdout == "id,v\n1,x\n1,y\n2,z\n"
    assert "1 key with several rows in b.csv" in r.stderr


def test_a_right_column_that_only_some_rows_have_is_in_every_row(tmp_path):
    r = join_files(tmp_path, '[{"id": 1}, {"id": 2}]', '[{"id": 1}, {"id": 2, "v": 5}]', "--to", "json",
                   "--on", "id", names=("a.json", "b.json"))
    assert strict_json(r.stdout) == [{"id": 1, "v": None}, {"id": 2, "v": 5}]


def test_long_key_lists_are_cut_and_counted(tmp_path):
    left = "id\n" + "".join(f"{i}\n" for i in range(1, 14))
    r = join_files(tmp_path, left, "id,v\n1,x\n", "--to", "csv", "--on", "id")
    assert "12 keys only in a.csv: 2, 3, 4, 5, 6, 7, 8, 9, 10, 11 and 2 more" in r.stderr


def test_the_report_keeps_umlauts_and_shows_stray_blanks(tmp_path):
    r = join_files(tmp_path, "city,a\nZürich ,1\n", "city,b\nZürich,2\n", "--to", "csv", "--on", "city")
    assert '"Zürich "' in r.stderr and '"Zürich"' in r.stderr


def test_filter_sort_and_select_use_the_joined_columns(tmp_path):
    r = join_files(tmp_path, JOIN_ORDERS, JOIN_CUSTOMERS, "--to", "csv", "--on", "customer_id=id",
                   "--how", "left", "--where", "name!=Ben", "--where", "name!=", "--sort", "total",
                   "--select", "name,total", "--rename", "name=customer", names=("a.csv", "c.json"))
    assert r.stdout == "customer,total\nAnna,15\nAnna,120.5\n"


def test_flatten_reaches_a_nested_key_in_either_file(tmp_path):
    left = '[{"n": 1, "user": {"id": 7}}]'
    right = '[{"ref": {"id": 7}, "v": "x"}]'
    names = ("a.json", "b.json")
    r = join_files(tmp_path, left, right, "--to", "json", "--flatten", "--on", "user__id=ref__id", names=names)
    assert strict_json(r.stdout) == [{"n": 1, "user__id": 7, "v": "x"}]
    r = join_files(tmp_path, left, right, "--to", "json", "--on", "user=ref", names=names)
    assert r.returncode != 0 and r.stdout == "" and "--flatten" in r.stderr


def test_encoding_is_only_used_for_a_join_file_that_is_not_utf8(tmp_path):
    left, utf8, cp = tmp_path / "a.csv", tmp_path / "u.csv", tmp_path / "w.csv"
    left.write_bytes("id\n1\n".encode("cp1252"))
    utf8.write_bytes("id,p\n1,5 €\n".encode("utf-8"))
    cp.write_bytes("id,p\n1,5 €\n".encode("cp1252"))
    for other in (utf8, cp):
        r = run(str(left), "--to", "csv", "--encoding", "cp1252", "--join", str(other), "--on", "id")
        assert r.stdout == "id,p\n1,5 €\n"


@pytest.mark.parametrize("args, message", [
    (["--on", "nope"], "no column named 'nope' in a.csv"),
    (["--on", "id=nope"], "no column named 'nope' in b.csv"),
    (["--on", "id="], "expected COLUMN"),
    ([], "--join needs the key column"),
    (["--on", "id", "--stream"], "without --stream"),
    (["--on", "id", "--join", "missing.csv"], "cannot read missing.csv"),
])
def test_wrong_join_options_write_nothing(tmp_path, args, message):
    r = join_files(tmp_path, "id,a\n1,2\n", "id,b\n1,3\n", "--to", "csv", *args)
    assert r.returncode != 0 and r.stdout == ""
    assert message in r.stderr and "Traceback" not in r.stderr


def test_on_without_join_is_refused():
    r = run("--to", "csv", "--on", "id", stdin="id\n1\n")
    assert r.returncode != 0 and "belong to --join" in r.stderr


@pytest.mark.parametrize("how", ["inner", "left"])
def test_join_gives_the_same_rows_as_sqlite(how):
    rng = random.Random(7)
    sizes = []
    for _ in range(60):
        def rows(value):
            return [{"k": rng.choice([None, 1, 2, 3, 4]), "c": rng.choice(["x", "y", None]), value: i}
                    for i in range(rng.randrange(1, 9))]
        left, right = rows("a"), rows("b")
        db = sqlite3.connect(":memory:")
        for table, value, data in (("l", "a", left), ("r", "b", right)):
            db.execute(f"CREATE TABLE {table} (k INTEGER, c TEXT, {value} INTEGER)")
            db.executemany(f"INSERT INTO {table} VALUES (:k, :c, :{value})", data)
        expected = db.execute(f"SELECT l.k, l.c, l.a, r.b FROM l {how} JOIN r "
                              "ON l.k = r.k AND l.c = r.c ORDER BY l.a, r.b").fetchall()
        db.close()
        got = t.join(left, right, [("k", "k"), ("c", "c")], how, NULLS)
        assert [tuple(r.values()) for r in got] == expected
        sizes.append(len(expected))
    assert max(sizes) > 5  # the random files do share keys


# ── one file per value: --split ────────────────────────────────────────────

def split_file(tmp_path, text, *args, name="in.csv", to="csv", column="k"):
    """Run --split on `text`; returns the process and the folder it was told to write to."""
    f = tmp_path / name
    f.write_text(text, encoding="utf-8")
    out = tmp_path / "out"
    return run(str(f), "--to", to, "--split", column, "-o", str(out), *args), out


def contents(folder):
    return {f.name: f.read_text(encoding="utf-8") for f in folder.iterdir()}


def test_split_writes_one_file_per_value_and_reports_them(tmp_path):
    r, out = split_file(tmp_path, "id,country\n1,AT\n2,DE\n3,AT\n4,\n", column="country")
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""
    assert contents(out) == {"AT.csv": "id,country\n1,AT\n3,AT\n", "DE.csv": "id,country\n2,DE\n",
                             "_empty.csv": "id,country\n4,\n"}
    assert r.stderr.splitlines() == [
        f"split: 4 rows by 'country' into 3 files in {out}",
        "  AT.csv: 2 rows", "  DE.csv: 1 row", "  _empty.csv: 1 row  (no value)"]


@pytest.mark.parametrize("value, stem", [
    ("AT", "AT"), ("Zürich", "Zürich"), ("New York", "New York"), ("v1.2", "v1.2"), ("東京", "東京"),
    ("A/B", "A_B"), ("A\\B", "A_B"), ("../../etc/passwd", "_._.._etc_passwd"), ("C:\\x", "C__x"),
    ("a<b>c:d\"e|f?g*h", "a_b_c_d_e_f_g_h"), ("a\nb\tc\0d", "a_b_c_d"),
    ("..", "_"), (".", "_"), ("...", "_"), (".hidden", "_hidden"), ("-rf", "_rf"), ("-5", "_5"),
    ("end.", "end"), (" x ", "x"), ("   ", "_"),
    ("CON", "_CON"), ("nul", "_nul"), ("com1.txt", "_com1.txt"), ("LPT9", "_LPT9"), ("COM¹", "_COM¹"),
    ("aux .x", "_aux .x"), ("CONTI", "CONTI"), ("com10", "com10"),
    ("safe\u202egpj", "safe_gpj"), ("\ud800", "_"),
    ("Zu\u0308rich", "Zürich"),
    ("x" * 300, "x" * 100), ("😀" * 100, "😀" * 50), ("x" * 99 + ". y", "x" * 99),
])
def test_a_value_becomes_a_name_every_system_can_store(tmp_path, value, stem):
    assert t._file_stem(value) == stem
    path = tmp_path / (stem + ".csv")
    path.write_text("ok", encoding="utf-8")
    assert [f.name for f in tmp_path.iterdir()] == [path.name]


@pytest.mark.parametrize("values, names", [
    (["AT", "at", "At"], ["AT", "at_2", "At_3"]),
    (["AT", "at", "at_2"], ["AT", "at_3", "at_2"]),
    (["A/B", "A_B", "A:B"], ["A_B_2", "A_B", "A_B_3"]),
    ([None, "_empty"], ["_empty_2", "_empty"]),
    (["Zu\u0308rich", "Zürich", "ZÜRICH"], ["Zürich_2", "Zürich", "ZÜRICH_3"]),
    (["x" * 100 + "a", "x" * 100 + "b"], ["x" * 100, "x" * 100 + "_2"]),
])
def test_two_values_never_share_a_file(values, names):
    assert list(map(t.split_names(values).get, values)) == names


def test_odd_values_reach_the_disk_and_the_report_names_them(tmp_path):
    rows = [{"k": v, "n": i} for i, v in enumerate(["at", "AT", "a/b", "../up", None, "", "NUL"])]
    r, out = split_file(tmp_path, json.dumps(rows), to="json", name="in.json")
    assert r.returncode == 0, r.stderr
    got = {name: [x["n"] for x in strict_json(text)] for name, text in contents(out).items()}
    assert got == {"at.json": [0], "AT_2.json": [1], "a_b.json": [2], "_._up.json": [3],
                   "_empty.json": [4, 5], "_NUL.json": [6]}
    assert sorted(f.name for f in tmp_path.iterdir()) == ["in.json", "out"]
    assert '  AT_2.json: 1 row  value "AT"' in r.stderr and '  a_b.json: 1 row  value "a/b"' in r.stderr


def test_split_overwrites_nothing_without_the_flag(tmp_path):
    r, out = split_file(tmp_path, "k,v\na,1\nb,2\n")
    (out / "a.csv").unlink()
    (out / "b.csv").write_text("mine", encoding="utf-8")
    (out / "old.csv").write_text("old", encoding="utf-8")
    r, _ = split_file(tmp_path, "k,v\na,3\nb,4\n")
    assert r.returncode != 0 and "1 file already in" in r.stderr and "b.csv" in r.stderr
    assert contents(out) == {"b.csv": "mine", "old.csv": "old"}  # not even the free name was used
    r, _ = split_file(tmp_path, "k,v\na,3\nb,4\n", "--overwrite")
    assert r.returncode == 0, r.stderr
    assert contents(out) == {"a.csv": "k,v\na,3\n", "b.csv": "k,v\nb,4\n", "old.csv": "old"}
    assert "also holds 1 other .csv file that this run did not write" in r.stderr


def test_split_never_replaces_an_input_file(tmp_path):
    for name, other in (("a.csv", "x.csv"), ("x.csv", "a.csv")):
        (tmp_path / name).write_text("k,v\na,1\n", encoding="utf-8")
        (tmp_path / other).write_text("k,w\na,2\n", encoding="utf-8")
        before = contents(tmp_path)
        r = run(str(tmp_path / name), "--to", "csv", "--join", str(tmp_path / other), "--on", "k",
                "--split", "k", "-o", str(tmp_path), "--overwrite")
        assert r.returncode != 0 and "is an input file" in r.stderr
        assert contents(tmp_path) == before


def test_split_by_a_column_that_is_filtered_dropped_or_renamed(tmp_path):
    r, out = split_file(tmp_path, "k,v\na,1\nb,2\na,3\nc,9\n", "--where", "v<9", "--sort", "v:desc",
                        "--select", "v", "--rename", "v=n")
    assert r.returncode == 0, r.stderr
    assert contents(out) == {"a.csv": "n\n3\n1\n", "b.csv": "n\n2\n"}
    r, out = split_file(tmp_path, "k,v\na,1\n", "--rename", "k=new", "--overwrite")
    assert contents(out)["a.csv"] == "new,v\na,1\n"


def test_split_by_a_joined_and_a_flattened_column(tmp_path):
    (tmp_path / "c.json").write_text('[{"id": 1, "at": {"city": "Graz"}}]', encoding="utf-8")
    r, out = split_file(tmp_path, "id,v\n1,5\n", "--join", str(tmp_path / "c.json"), "--on", "id",
                        "--flatten", column="at__city")
    assert contents(out) == {"Graz.csv": "id,v,at__city\n1,5,Graz\n"}, r.stderr


def test_types_and_columns_are_the_same_in_every_file(tmp_path):
    # Alone, b's zip would be a number, its total an integer and its note missing.
    text = "k,zip,total,note\na,01067,1.5,x\nb,80331,2,\n"
    r, out = split_file(tmp_path, text, to="json")
    assert strict_json(contents(out)["b.json"]) == [{"k": "b", "zip": "80331", "total": 2, "note": None}]
    r, out = split_file(tmp_path, text, "--dialect", "postgres", to="sql")
    heads = [c.split(";")[0] for n, c in contents(out).items() if n.endswith(".sql")]
    assert len(heads) == 2 and heads[0] == heads[1] and '"total" DOUBLE PRECISION' in heads[0]
    rows = '[{"k": "a", "x": 1}, {"k": "b", "y": 2}]'
    for to, name, header in (("csv", "b.csv", "k,x,y"), ("markdown", "b.md", "| k | x | y |")):
        r, out = split_file(tmp_path, rows, to=to, name="in.json")
        assert contents(out)[name].splitlines()[0] == header


def test_split_sql_files_load_into_one_table_like_the_unsplit_output(tmp_path):
    rng = random.Random(3)
    text = "k,n,s\n" + "".join(f"{rng.choice(['AT', 'at', 'x/y', '', 'NUL'])},{rng.choice([1, 2.5, ''])},"
                               f"{rng.choice(['01', '7', ''])}\n" for _ in range(200))
    r, out = split_file(tmp_path, text, to="sql")
    assert r.returncode == 0, r.stderr

    def load(*scripts):
        db = sqlite3.connect(":memory:")
        for script in scripts:
            db.executescript(script)
        rows = db.execute("SELECT k, n, s, typeof(n), typeof(s) FROM data").fetchall()
        db.close()
        return sorted(rows, key=repr)

    files = contents(out)
    assert len(files) == 5
    assert load(*files.values()) == load(run(str(tmp_path / "in.csv"), "--to", "sql").stdout)


@pytest.mark.parametrize("to, ext", [("tsv", "tsv"), ("json", "json"), ("ndjson", "ndjson"), ("sql", "sql"),
                                     ("yaml", "yaml"), ("markdown", "md"), ("md", "md"), ("toml", "toml")])
def test_split_works_for_every_output_format(tmp_path, to, ext):
    r, out = split_file(tmp_path, "k,v\na,1\nb,2\n", to=to)
    assert r.returncode == 0, r.stderr
    files = contents(out)
    assert sorted(files) == [f"a.{ext}", f"b.{ext}"]
    single = run("--to", to, stdin="k,v\na,1\n").stdout
    assert files[f"a.{ext}"] == single


def test_equal_numbers_are_one_file_and_booleans_are_not_numbers(tmp_path):
    r, out = split_file(tmp_path, '[{"k": 1}, {"k": 1.0}, {"k": "1"}, {"k": true}]', to="ndjson",
                        name="in.json")
    assert contents(out) == {"1.ndjson": '{"k": 1}\n{"k": 1.0}\n{"k": "1"}\n', "true.ndjson": '{"k": true}\n'}


def test_too_many_values_stop_before_writing(tmp_path):
    text = "k\n" + "".join(f"{i}\n" for i in range(1001))
    r, out = split_file(tmp_path, text)
    assert r.returncode != 0 and "1,001 different values" in r.stderr and not out.exists()
    r, out = split_file(tmp_path, "k\n1\n2\n3\n", "--max-files", "2")
    assert r.returncode != 0 and not out.exists()
    r, out = split_file(tmp_path, "k\n1\n2\n3\n", "--max-files", "3")
    assert r.returncode == 0 and len(contents(out)) == 3


def test_a_long_report_is_cut_but_shows_changed_names(tmp_path):
    r, _ = split_file(tmp_path, "k\n" + "".join(f"v{i}\n" for i in range(30)) + "a/b\n")
    lines = r.stderr.splitlines()
    assert len(lines) == 22 and lines[1] == '  a_b.csv: 1 row  value "a/b"' and lines[-1] == "  and 11 more"


def test_split_without_rows_writes_nothing(tmp_path):
    r, out = split_file(tmp_path, "k,v\na,1\n", "--where", "v>5")
    assert r.returncode == 0 and "no file was written" in r.stderr and not out.exists()


@pytest.mark.parametrize("args, message", [
    (["--split", "nope", "-o", "OUT"], "No column named 'nope'"),
    (["--split", "k"], "with -o"),
    (["--split", "k", "-o", "OUT", "--stream"], "without --stream"),
    (["--split", "k", "-o", "FILE"], "must be a folder"),
    (["--overwrite", "-o", "OUT"], "belong to --split"),
    (["--max-files", "5"], "belong to --split"),
])
def test_wrong_split_options_write_nothing(tmp_path, args, message):
    (tmp_path / "FILE").write_text("mine", encoding="utf-8")
    args = [str(tmp_path / a) if a in ("OUT", "FILE") else a for a in args]
    r = run("--to", "csv", *args, stdin="k,v\na,1\n")
    assert r.returncode != 0 and r.stdout == "" and message in r.stderr and "Traceback" not in r.stderr
    assert contents(tmp_path) == {"FILE": "mine"}


def test_split_by_nested_data_is_refused(tmp_path):
    r, out = split_file(tmp_path, '[{"k": {"a": 1}}]', to="json", name="in.json")
    assert r.returncode != 0 and "--flatten" in r.stderr and not out.exists()


# ── input formats and the format table ─────────────────────────────────────

SAMPLES = {
    "csv": "a,b\n1,x\n2,y\n",
    "tsv": "a\tb\n1\tx\n2\ty\n",
    "json": '[{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]',
    "ndjson": '{"a": 1, "b": "x"}\n{"a": 2, "b": "y"}\n',
    "yaml": "- a: 1\n  b: x\n- a: 2\n  b: y\n",
    "toml": '[[row]]\na = 1\nb = "x"\n\n[[row]]\na = 2\nb = "y"\n',
    "md": "| a | b |\n| --- | --- |\n| 1 | x |\n| 2 | y |\n",
}
OUTPUTS = ["csv", "tsv", "json", "ndjson", "sql", "yaml", "markdown", "toml"]


@pytest.mark.parametrize("to", OUTPUTS)
@pytest.mark.parametrize("src", list(SAMPLES))
def test_every_documented_input_converts_to_every_documented_output(tmp_path, src, to):
    if src == "yaml":
        pytest.importorskip("yaml")
    if src == "toml":
        needs_toml()
    f = tmp_path / f"d.{src}"
    f.write_text(SAMPLES[src], encoding="utf-8")
    res = run(str(f), "--to", to)
    assert res.returncode == 0, res.stderr
    assert "x" in res.stdout and "y" in res.stdout
    if to == "json":
        assert strict_json(res.stdout) == [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]


@pytest.mark.parametrize("ext", ["xml", "html"])
def test_an_unknown_extension_is_refused_not_read_as_csv(tmp_path, ext):
    f = tmp_path / f"d.{ext}"
    f.write_text("<a><b>1</b></a>", encoding="utf-8")
    res = run(str(f), "--to", "json")
    assert res.returncode != 0 and res.stdout == ""
    assert f"'.{ext}'" in res.stderr and "--from" in res.stderr


def test_plain_text_and_extensionless_files_still_count_as_csv(tmp_path):
    for name in ("d.txt", "d.dat", "data"):
        f = tmp_path / name
        f.write_text(SAMPLES["csv"], encoding="utf-8")
        res = run(str(f), "--to", "json")
        assert res.returncode == 0 and json.loads(res.stdout)[0] == {"a": 1, "b": "x"}
    assert t._detect_format("-") == "csv"
