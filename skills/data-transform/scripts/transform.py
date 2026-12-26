#!/usr/bin/env python3
"""
transform.py — Universal data format converter
Part of the claude-skill-data-transform skill.

Supported conversions (from → to):
  CSV / TSV  → json, ndjson, sql, yaml, markdown, toml, csv, tsv
  JSON       → csv, ndjson, sql, yaml, markdown, toml
  NDJSON     → csv, json, sql, yaml, markdown
  YAML       → csv, json, ndjson, sql, markdown
  TOML       → csv, json, ndjson, sql, yaml, markdown
  Markdown   → csv, json, ndjson, sql, yaml, toml       (a table in a .md file)

Requirements: Python 3.8+  (stdlib only)
Optional:     pip install pyyaml   # for YAML input/output
              pip install tomli    # for TOML input on Python 3.8-3.10 (built in since 3.11)

Usage:
  python transform.py data.csv --to json
  python transform.py data.csv --to json --pretty
  python transform.py data.json --to sql --table users --dialect postgres
  python transform.py data.csv --to markdown
  python transform.py nested.json --to csv --flatten --sep .
  python transform.py orders.json --to csv --explode items
  python transform.py data.csv --to yaml --null-values "N/A,#N/A,unknown"
  cat records.ndjson | python transform.py --from ndjson --to csv
  python transform.py big.csv --to ndjson --stream
  python transform.py data.csv --to sql -o seed.sql
  python transform.py orders.csv --to csv --where "total>=100" --sort total:desc --select id,total
  python transform.py orders.csv --to csv --join customers.json --on customer_id=id
  python transform.py orders.csv --to csv --split country -o by-country/
"""

import argparse
import copy
import csv
import datetime
import io
import json
import operator
import os
import re
import sys
import unicodedata
from typing import Any, Callable, Dict, Iterator, List, Optional

# ── Optional dependencies ──────────────────────────────────────────────────

try:
    import yaml as _yaml
    _HAS_YAML = True
except ImportError:
    _HAS_YAML = False

try:
    import tomllib as _toml  # Python 3.11+
except ImportError:
    try:
        import tomli as _toml  # the same parser as a package, for older versions
    except ImportError:
        _toml = None

# ── Types & constants ─────────────────────────────────────────────────────

Row = Dict[str, Any]

_DEFAULT_NULLS = "null,NULL,N/A,n/a,NA,na,None,none,-,—,nil,NaN"

# Only ISO dates (2024-01-31) that name a real calendar day go into DATE columns: MySQL
# rejects 01/31/2024 in a DATE column, PostgreSQL reads 01/02/2024 as January or February
# depending on the server's DateStyle, and 2024-02-30 fails in both. Other spellings stay text.
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$", re.ASCII)


def _is_date(s: str) -> bool:
    m = _DATE_RE.match(s)
    if not m:
        return False
    try:
        datetime.date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return False
    return True


# Numbers: no leading zeros ("007" stays text), ASCII digits only, no nan/inf.
_INT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)$", re.ASCII)
_FLOAT_RE = re.compile(
    r"^[+-]?(?:(?:0|[1-9][0-9]*)\.[0-9]*|\.[0-9]+|(?:0|[1-9][0-9]*)(?=[eE]))(?:[eE][+-]?[0-9]+)?$",
    re.ASCII,
)

# SQL type promotion: index position is the "rank" (higher = more general)
_TYPE_RANK = {"boolean": 0, "integer": 1, "float": 2, "date": 3, "text": 4}

_SQL_TYPES = {
    "boolean": {"sqlite": "INTEGER",  "mysql": "TINYINT(1)", "postgres": "BOOLEAN"},
    "integer": {"sqlite": "INTEGER",  "mysql": "INT",         "postgres": "INTEGER"},
    "float":   {"sqlite": "REAL",     "mysql": "DOUBLE",      "postgres": "DOUBLE PRECISION"},
    "date":    {"sqlite": "TEXT",     "mysql": "DATE",         "postgres": "DATE"},
    "text":    {"sqlite": "TEXT",     "mysql": "TEXT",         "postgres": "TEXT"},
}


# ── Utilities ─────────────────────────────────────────────────────────────

def _detect_encoding(path: str) -> str:
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            with open(path, "r", encoding=enc) as f:
                f.read(8192)
            return enc
        except UnicodeDecodeError:
            continue
    return "latin-1"


def _detect_format(path: Optional[str]) -> str:
    if not path or path == "-":
        return "csv"
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    known = {
        "csv": "csv", "txt": "csv", "dat": "csv", "": "csv",
        "tsv": "tsv", "tab": "tsv",
        "json": "json",
        "ndjson": "ndjson", "jsonl": "ndjson",
        "yaml": "yaml", "yml": "yaml",
        "toml": "toml",
        "md": "markdown", "markdown": "markdown",
    }
    if ext not in known:
        # Reading an XML file as CSV used to give an empty or garbled result without
        # any message; say so instead.
        sys.exit(f"Cannot tell the input format of '.{ext}' files. Input formats are csv, tsv, "
                 "json, ndjson, yaml, toml and markdown; if the file really is one of them, pass --from.")
    return known[ext]


def _infer(s: str, nulls: frozenset) -> Any:
    """Parse a CSV string into the most specific Python type."""
    if s in nulls or s == "":
        return None
    lo = s.lower()
    if lo in ("true", "yes", "on"):
        return True
    if lo in ("false", "no", "off"):
        return False
    # Strict ASCII number syntax. Python's int()/float() would also accept "1_000", "٣",
    # "nan" and "inf", and "01234" would come back as 1234.0 - corrupting IDs and ZIP codes.
    if _INT_RE.match(s):
        return int(s)
    if _FLOAT_RE.match(s):
        return float(s)
    return s


def _kind(v: Any) -> str:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    return "text" if isinstance(v, str) else "other"


def infer_columns(rows: List[Row], nulls: frozenset, text: frozenset = frozenset()) -> List[Row]:
    """Infer types per column instead of per value.

    Each string is parsed with _infer(); a column whose non-null values come out as different
    kinds (a ZIP column with "01067" and "80331", a column with "yes" and "maybe") keeps its
    original strings in every row, so one column never holds both numbers and text.
    Integers and floats count as the same kind. Columns named in `text` stay text in any case.
    """
    typed = [{k: (_infer(v, nulls) if isinstance(v, str) else v) for k, v in r.items()}
             for r in rows]
    kinds: Dict[Any, str] = {}
    text_cols = set(text)
    for r in typed:
        for k, v in r.items():
            if v is None or k in text_cols:
                continue
            if kinds.setdefault(k, _kind(v)) != _kind(v):
                text_cols.add(k)
    if text_cols:
        for raw, r in zip(rows, typed):
            for k in text_cols:
                if r.get(k) is not None and isinstance(raw.get(k), str):
                    r[k] = raw[k]
    return typed


# ── Readers ───────────────────────────────────────────────────────────────

def _open(source, encoding: str, mode: str = "r", newline: str = ""):
    if isinstance(source, (str, bytes, os.PathLike)):
        return open(source, mode, encoding=encoding, newline=newline), True
    return source, False


def read_csv(source, delimiter: str = ",", has_header: bool = True,
             nulls: frozenset = frozenset(), infer: bool = True,
             encoding: str = "utf-8") -> Iterator[Row]:
    fh, owned = _open(source, encoding, newline="")
    try:
        if has_header:
            reader = csv.DictReader(fh, delimiter=delimiter)
            for row in reader:
                yield {k: (_infer(v, nulls) if infer else v)
                       for k, v in row.items()}
        else:
            for row in csv.reader(fh, delimiter=delimiter):
                d = {f"col{i}": v for i, v in enumerate(row)}
                yield {k: (_infer(v, nulls) if infer else v) for k, v in d.items()}
    finally:
        if owned:
            fh.close()


def read_json(source, encoding: str = "utf-8") -> Iterator[Row]:
    fh, owned = _open(source, encoding)
    try:
        data = json.load(fh)
    finally:
        if owned:
            fh.close()
    if isinstance(data, list):
        yield from data
    elif isinstance(data, dict):
        yield data
    else:
        raise ValueError(f"JSON root must be array or object, got {type(data).__name__}")


def read_ndjson(source, encoding: str = "utf-8") -> Iterator[Row]:
    fh, owned = _open(source, encoding)
    try:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)
    finally:
        if owned:
            fh.close()


def read_yaml(source, encoding: str = "utf-8") -> Iterator[Row]:
    if not _HAS_YAML:
        sys.exit("YAML input requires PyYAML:  pip install pyyaml")
    fh, owned = _open(source, encoding)
    try:
        data = _yaml.safe_load(fh)
    finally:
        if owned:
            fh.close()
    if isinstance(data, list):
        yield from data
    elif isinstance(data, dict):
        yield data


def _toml_plain(v: Any) -> Any:
    """TOML values that JSON does not know as text: dates and times in ISO form, nan and inf by
    name (as from a CSV cell)."""
    if isinstance(v, dict):
        return {k: _toml_plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_toml_plain(x) for x in v]
    if isinstance(v, (datetime.date, datetime.time)):  # datetime is a date
        return v.isoformat()
    if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
        return str(v)
    return v


def read_toml(source, encoding: str = "utf-8") -> Iterator[Row]:
    """A file that holds one array of tables and nothing else ([[record]] ..., what write_toml
    makes) gives one row per table. Any other document is one row, like a JSON object."""
    if _toml is None:
        sys.exit("TOML input requires Python 3.11+, or on older versions:  pip install tomli")
    fh, owned = _open(source, encoding)
    try:
        text = fh.read()
    finally:
        if owned:
            fh.close()
    try:
        data = _toml_plain(_toml.loads(text))
    except _toml.TOMLDecodeError as e:
        sys.exit(f"Not valid TOML: {e}")
    only = next(iter(data.values())) if len(data) == 1 else None
    if isinstance(only, list) and only and all(isinstance(x, dict) for x in only):
        yield from only
    elif data:
        yield data


# A table's second line, e.g. |---|:-:|. The pipe is required: "---" alone is a heading or a rule.
_MD_DELIM_RE = re.compile(r"^(?=.*\|)\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
_MD_FENCE_RE = re.compile(r"^\s*(`{3,}(?=[^`]*$)|~{3,})(.*)$")
# What ends a table besides an empty line, as on GitHub: heading, quote, list item, block HTML.
_MD_BLOCK_RE = re.compile(
    r"^\s*(?:#{1,6}(?:\s|$)|>|[-*+]\s|\d{1,9}[.)]\s|<!--|"
    r"</?(?:details|div|h[1-6]|hr|ol|p|section|summary|table|ul)\b)", re.IGNORECASE)


def _md_cells(line: str) -> List[str]:
    """Cells of one table line. \\| is a pipe inside a cell (what write_markdown makes); every
    other backslash and all inline formatting stay as written."""
    line = line.strip()
    cells = re.split(r"(?<!\\)\|", line[1:] if line.startswith("|") else line)
    if len(cells) > 1 and cells[-1] == "":  # the closing pipe
        cells.pop()
    return [c.strip().replace("\\|", "|") for c in cells]


def _md_columns(header: List[str]) -> List[str]:
    """Column names: an empty one becomes col0, col1, ... and a repeated one gets _2, _3, ...,
    so that no column overwrites another."""
    names: List[str] = []
    for i, name in enumerate(header):
        base = name or f"col{i}"
        name, n = base, 2
        while name in names or (name != base and name in header):
            name, n = f"{base}_{n}", n + 1
        names.append(name)
    return names


def _md_tables(text: str) -> List[List[tuple]]:
    """Every pipe table as [(line number, cells), ...], the header first. Tables inside code
    fences count only when there is no other: chat answers often put the table in a fence."""
    lines = re.split(r"\r\n|\r|\n", text)
    plain: List[List[tuple]] = []
    fenced: List[List[tuple]] = []
    fence = ""
    i = 0
    while i < len(lines):
        m = _MD_FENCE_RE.match(lines[i])
        if m and not fence:
            fence = m[1]
        elif m and m[1].startswith(fence) and not m[2].strip():
            fence = ""
        elif i + 1 < len(lines) and lines[i].strip() and _MD_DELIM_RE.match(lines[i + 1]):
            header = _md_cells(lines[i])
            if len(header) == len(_md_cells(lines[i + 1])):
                table = [(i + 1, header)]
                i += 2
                while i < len(lines) and lines[i].strip() and not (
                        _MD_FENCE_RE.match(lines[i]) or _MD_BLOCK_RE.match(lines[i])):
                    table.append((i + 1, _md_cells(lines[i])))
                    i += 1
                (fenced if fence else plain).append(table)
                continue
        i += 1
    return plain or fenced


def read_markdown(source, encoding: str = "utf-8", number: Optional[int] = None) -> Iterator[Row]:
    """The rows of one pipe table (the first by default). All values are strings."""
    fh, owned = _open(source, encoding)
    try:
        tables = _md_tables(fh.read())
    finally:
        if owned:
            fh.close()
    if not tables:
        sys.exit("No Markdown table found. A table needs a header line and a line like |---|---| under it.")
    if number is not None and not 1 <= number <= len(tables):
        sys.exit(f"--md-table {number}: the input has {len(tables)} table(s), counted from 1.")
    (_, header), *body = tables[number - 1 if number else 0]
    names = _md_columns(header)
    if number is None and len(tables) > 1:
        print(f"warning: the input has {len(tables)} tables; reading the first "
              f"({', '.join(names)}). Pass --md-table N for another one.", file=sys.stderr)
    for line, cells in body:
        if any(cells[len(names):]):
            print(f"warning: line {line} has more cells than the header; dropped: "
                  f"{', '.join(cells[len(names):])}. A pipe inside a cell is written \\|.",
                  file=sys.stderr)
        yield dict(zip(names, cells + [""] * (len(names) - len(cells))))


# ── Transformations ───────────────────────────────────────────────────────

def flatten(row: Any, sep: str = "__", prefix: str = "") -> Row:
    """Recursively flatten nested dicts. Arrays are JSON-stringified."""
    if not isinstance(row, dict):
        return {prefix: row} if prefix else {"value": row}
    out: Row = {}
    for k, v in row.items():
        key = f"{prefix}{sep}{k}" if prefix else k
        if isinstance(v, dict):
            out.update(flatten(v, sep, key))
        elif isinstance(v, list):
            out[key] = json.dumps(v, ensure_ascii=False)
        else:
            out[key] = v
    return out


def explode(rows: Iterator[Row], field: str, sep: str = "__") -> Iterator[Row]:
    """Yield one row per element in the named array field.

    `field` may be a top-level key or a path into nested objects ("order.items" or
    "order__items": split on `sep` or "."). Run this BEFORE flatten(), which turns arrays
    into JSON strings. An empty array keeps the row with the field set to null, so no row
    disappears silently.
    """
    for row in rows:
        if not isinstance(row, dict):
            yield row
            continue
        if field in row:
            val = row[field]
            if isinstance(val, list):
                base = {k: v for k, v in row.items() if k != field}
                if not val:
                    yield {**base, field: None}
                for item in val:
                    new = dict(base)
                    if isinstance(item, dict):
                        new.update({f"{field}__{k}": v for k, v in item.items()})
                    else:
                        new[field] = item
                    yield new
            else:
                yield row
            continue
        path = next((field.split(s) for s in (sep, ".") if s and s in field), None)
        parent: Any = row
        for key in (path or [])[:-1]:
            parent = parent.get(key) if isinstance(parent, dict) else None
        if path and isinstance(parent, dict) and isinstance(parent.get(path[-1]), list):
            items = parent[path[-1]] or [None]
            for item in items:
                new = copy.deepcopy(row)
                node = new
                for key in path[:-1]:
                    node = node[key]
                node[path[-1]] = item
                yield new
        else:
            yield row


# ── Rows and columns: --where, --sort, --select, --rename ──────────────────

_WHERE_RE = re.compile(r"^(.+?)\s*(==|!=|<=|>=|=|<|>|~)\s*(.*)$", re.DOTALL)
_ORDER = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}


def _names(text: str, option: str) -> List[str]:
    """A comma-separated list; a name that holds a comma goes in double quotes, as in CSV."""
    names = [n.strip() for n in next(csv.reader([text], skipinitialspace=True), [])]
    if not names or "" in names:
        sys.exit(f"{option} {text!r}: expected column names separated by commas.")
    return names


def parse_where(text: str) -> tuple:
    """'total >= 100' -> (column, operator, value as written)."""
    m = _WHERE_RE.match(text.strip())
    if not m:
        sys.exit(f"--where {text!r}: expected COLUMN OPERATOR VALUE with one of = != < <= > >= ~, "
                 "e.g. --where \"total>=100\".")
    column, op, value = m[1].strip(), m[2].replace("==", "="), m[3]
    if not value and op not in ("=", "!="):
        sys.exit(f"--where {text!r}: {op} needs a value.")
    return column, op, "" if value == '""' else value


def parse_sort(text: str) -> List[tuple]:
    """'total:desc,name' -> [('total', True), ('name', False)]."""
    keys = []
    for name in _names(text, "--sort"):
        base, colon, direction = name.rpartition(":")
        if colon and base and direction.lower() in ("asc", "desc"):
            keys.append((base, direction.lower() == "desc"))
        else:
            keys.append((name, False))
    return keys


def parse_rename(text: str) -> Dict[str, str]:
    """'old=new,old2=new2' -> {'old': 'new', 'old2': 'new2'}."""
    out: Dict[str, str] = {}
    for pair in _names(text, "--rename"):
        old, _, new = (x.strip() for x in pair.partition("="))
        if not old or not new:
            sys.exit(f"--rename {pair!r}: expected OLD=NEW.")
        if old in out:
            sys.exit(f"--rename names the column {old!r} twice.")
        out[old] = new
    return out


def matches(have: Any, column: str, op: str, value: str, nulls: frozenset) -> bool:
    """One --where condition on one cell. The value is read like a CSV cell; in double quotes it
    is text. A comparison that has no sensible answer stops the run, because leaving the row
    out would look like a result."""
    quoted = len(value) >= 2 and value[0] == value[-1] == '"'
    text = value[1:-1] if quoted else value
    want = text if quoted else _infer(value, nulls)
    if have is None:
        return {"=": want is None, "!=": want is not None}.get(op, False)
    if want is None and value == "" and op in ("=", "!="):
        return (have == "") == (op == "=")
    if isinstance(have, (dict, list)):
        sys.exit(f"--where: column {column!r} holds nested data; use --flatten or --explode first.")
    if op == "~":
        return text.casefold() in str(_csv_cell(have)).casefold()
    if op in ("=", "!="):
        same = have == text if isinstance(have, str) else _kind(have) == _kind(want) and have == want
        return same == (op == "=")
    if _kind(have) == _kind(want) == "number":
        return _ORDER[op](have, want)
    if isinstance(have, str) and isinstance(want, str):
        return _ORDER[op](have, want)
    hint = ""
    if isinstance(have, str) and _kind(want) == "number":
        hint = (f" The column holds text. Write '\"{text}\"' to compare as text; if only some cells "
                "are no numbers, name them in --null-values.")
    sys.exit(f"--where: cannot compare {column} = {have!r} with {value!r} by {op}.{hint}")


def _sort_key(v: Any) -> tuple:
    """Numbers, then booleans, then text without regard to case, then nested values."""
    if isinstance(v, str):
        return 2, v.casefold(), v
    if isinstance(v, (dict, list)):
        return 3, json.dumps(v, ensure_ascii=False, default=str)
    return (1 if isinstance(v, bool) else 0), v


def sort_rows(rows: List[Row], keys: List[tuple]) -> List[Row]:
    """Stable sort; rows without a value come last in both directions."""
    for name, desc in reversed(keys):
        filled = [r for r in rows if r.get(name) not in (None, "")]
        empty = [r for r in rows if r.get(name) in (None, "")]
        rows = sorted(filled, key=lambda r: _sort_key(r[name]), reverse=desc) + empty
    return rows


def _rename_row(row: Row, names: Dict[str, str]) -> Row:
    out: Row = {}
    for k, v in row.items():
        new = names.get(k, k)
        if new in out:
            sys.exit(f"--rename: two columns would be called {new!r}.")
        out[new] = v
    return out


def shape(rows: Iterator[Row], where: List[tuple], sort: List[tuple], select: List[str],
          rename: Dict[str, str], nulls: frozenset, split: Optional[str] = None,
          split_values: Optional[List[Any]] = None) -> Iterator[Row]:
    """Filter, sort, select, rename, in this order, so every option but the last step uses the
    names of the input and a filter may use a column that is not selected. The same goes for the
    column `split`: its value of every row that comes out is appended to `split_values`."""
    not_selected = [c for c in rename if select and c not in select]
    if not_selected:
        sys.exit(f"--rename: {', '.join(not_selected)} is not in --select.")
    seen: Dict[Any, None] = {}
    kept = 0

    def filtered() -> Iterator[Row]:
        nonlocal kept
        for row in rows:
            if not isinstance(row, dict):
                sys.exit("--where, --sort, --select, --rename and --split need rows with named columns; "
                         f"the input holds {row!r}.")
            seen.update(dict.fromkeys(row))
            if all(matches(row.get(c), c, op, v, nulls) for c, op, v in where):
                kept += 1
                yield row

    for row in (sort_rows(list(filtered()), sort) if sort else filtered()):
        if split is not None and split_values is not None:
            split_values.append(row.get(split))
        if select:
            # A column that this row lacks is null: every row has the same columns in this order.
            row = {c: row.get(c) for c in select}
        yield _rename_row(row, rename) if rename else row

    # Rows may differ in their columns, so a name is only known to be wrong at the end. Without
    # --stream nothing has been written by then.
    wanted = [c for c, _, _ in where] + [c for c, _ in sort] + select + list(rename)
    if split is not None:
        wanted.append(split)
    unknown = [c for c in dict.fromkeys(wanted) if c not in seen]
    if seen and unknown:
        sys.exit(f"No column named {', '.join(map(repr, unknown))}. "
                 f"Columns: {', '.join(str(c) for c in seen if c is not None)}")
    if seen and not kept:
        print("warning: no row matches --where.", file=sys.stderr)


# ── Two files: --join, --on, --how ─────────────────────────────────────────

def parse_on(text: str) -> List[tuple]:
    """'customer_id=id,country' -> [('customer_id', 'id'), ('country', 'country')]."""
    pairs = []
    for item in _names(text, "--on"):
        left, eq, right = (x.strip() for x in item.partition("="))
        if not left or (eq and not right):
            sys.exit(f"--on {item!r}: expected COLUMN or COLUMN=COLUMN_IN_THE_OTHER_FILE.")
        pairs.append((left, right or left))
    return pairs


def _join_side(rows: List[Any], cols: List[str], name: str) -> None:
    """Stop if the key columns cannot be used."""
    for row in rows:
        if not isinstance(row, dict):
            sys.exit(f"--join needs rows with named columns; {name} holds {row!r}.")
        for c in cols:
            if isinstance(row.get(c), (dict, list)):
                sys.exit(f"--on: column {c!r} of {name} holds nested data; use --flatten first.")
    have = _all_keys(rows)
    missing = [c for c in cols if c not in have]
    if rows and missing:
        sys.exit(f"--on: no column named {', '.join(map(repr, missing))} in {name}. "
                 f"Columns: {', '.join(str(c) for c in have if c is not None)}")


def _key_text(v: Any) -> str:
    """A key as text: 5 and 5.0 are the same number, so they are the same text."""
    return str(int(v)) if isinstance(v, float) and v.is_integer() else str(_csv_cell(v))


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def _key_list(keys: Dict[tuple, Any], limit: int = 10) -> str:
    """Text in quotes, so that "5" and 5 or a trailing space can be told apart."""
    shown = [" + ".join(json.dumps(v, ensure_ascii=False, default=str) for v in k)
             for k in list(keys)[:limit]]
    return ", ".join(shown) + (f" and {len(keys) - limit:,} more" if len(keys) > limit else "")


def join(left: List[Row], right: List[Row], on: List[tuple], how: str, nulls: frozenset,
         cells: tuple = (False, False), names: tuple = ("the input", "the other file")) -> List[Row]:
    """Rows of `left` with the columns of the `right` rows that have the same key.

    `cells` says for each side whether its strings are cells that still need their type (CSV,
    Markdown). The type of a key column is decided over both files: 80331 is a number in a file
    without "01067" and text in a file with it, and must match all the same. Keys of different
    kinds are compared as text. An empty key matches nothing, as in SQL. What found no partner
    is reported on stderr.
    """
    sides = [left, right]
    for i, rows in enumerate(sides):
        _join_side(rows, [pair[i] for pair in on], names[i])
    as_text = []
    for pair in on:
        kinds = set()
        for rows, col, cell in zip(sides, pair, cells):
            for row in rows:
                v = row.get(col)
                v = _infer(v, nulls) if cell and isinstance(v, str) else v
                if v not in (None, ""):
                    kinds.add(_kind(v))
        as_text.append(len(kinds) > 1)
    left, right = (
        infer_columns(rows, nulls, frozenset(p[i] for p, text in zip(on, as_text) if text))
        if cells[i] else rows for i, rows in enumerate(sides))

    def key(row: Row, i: int) -> Optional[tuple]:
        values = [row.get(pair[i]) for pair in on]
        if any(v is None or v == "" for v in values):
            return None
        return tuple(_key_text(v) if text else v for v, text in zip(values, as_text))

    partners: Dict[tuple, List[Row]] = {}
    empty = [0, 0]
    for row in right:
        k = key(row, 1)
        if k is None:
            empty[1] += 1
        else:
            partners.setdefault(k, []).append(row)

    # The key columns of the right side repeat the left ones and are dropped. Any other name that
    # both sides use gets a number, so that no column overwrites another.
    right_keys = {pair[1] for pair in on}
    extra = [c for c in _all_keys(right) if c not in right_keys]
    left_cols = set(_all_keys(left))
    taken = left_cols | set(extra)
    new_names: Dict[Any, Any] = {}
    for c in extra:
        name, n = c, 2
        if c in left_cols:
            while name in taken:
                name, n = f"{c}_{n}", n + 1
            taken.add(name)
            print(f"warning: both files have a column {c!r}; the one from {names[1]} is now "
                  f"{name!r}.", file=sys.stderr)
        new_names[c] = name

    out: List[Row] = []
    used: Dict[tuple, None] = {}
    alone: Dict[tuple, None] = {}
    matched = 0
    for row in left:
        k = key(row, 0)
        found = partners.get(k, []) if k is not None else []
        if found:
            matched += 1
            used[k] = None
        elif k is None:
            empty[0] += 1
        else:
            alone[k] = None
        for other in found or ([{}] if how == "left" else []):
            out.append({**row, **{new: other.get(c) for c, new in new_names.items()}})

    rest = len(left) - matched
    fate = "left out" if how == "inner" else "kept with empty columns"
    print(f"join: {matched:,} of {_plural(len(left), 'row')} of {names[0]} found a partner in "
          f"{names[1]}" + (f"; {rest:,} {fate}" if rest else "")
          + f"; {_plural(len(out), 'row')} in the result.", file=sys.stderr)
    unused = {k: None for k in partners if k not in used}
    for i, keys in enumerate((alone, unused)):
        if keys:
            print(f"  {_plural(len(keys), 'key')} only in {names[i]}: {_key_list(keys)}", file=sys.stderr)
        if empty[i]:
            print(f"  {_plural(empty[i], 'row')} of {names[i]} without a key", file=sys.stderr)
    several = {k: None for k in used if len(partners[k]) > 1}
    if several:
        print(f"  {_plural(len(several), 'key')} with several rows in {names[1]}, each gives a row "
              f"of its own: {_key_list(several)}", file=sys.stderr)
    return out


# ── One file per value: --split ───────────────────────────────────────────

_EXTENSIONS = {"markdown": "md"}  # every other output format is its own extension
_MAX_FILES = 1000

# Names that Windows keeps for devices, with any extension: writing to NUL.csv loses the data.
_DEVICE_RE = re.compile(r"^(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])\s*(?:\.|$)",
                        re.IGNORECASE)


def _file_stem(text: str) -> str:
    """`text` as a file name (without extension) that every common system can store. What cannot
    be in a name becomes "_": path separators and other characters Windows forbids, control and
    invisible characters, a dot or "-" at the start (hidden file; read as an option by rm *)."""
    s = "".join("_" if ch in '<>:"/\\|?*' or unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp")
                else ch for ch in unicodedata.normalize("NFC", text))
    s = re.sub(r"^[.-]", "_", s.strip())
    s = s[:100].encode("utf-8")[:200].decode("utf-8", "ignore")  # systems allow 255 bytes
    s = s.rstrip(". ")  # Windows drops these without a word
    return "_" + s if not s or _DEVICE_RE.match(s) else s


def split_groups(rows: List[Row], values: List[Any], column: str) -> Dict[Optional[str], List[Row]]:
    """Value as text -> its rows, in the order of first appearance; None holds the rows without a
    value. 5, 5.0 and "5" are the same value, as in join()."""
    groups: Dict[Optional[str], List[Row]] = {}
    for row, v in zip(rows, values):
        if isinstance(v, (dict, list)):
            sys.exit(f"--split: column {column!r} holds nested data; use --flatten or --explode first.")
        groups.setdefault(None if v is None or v == "" else _key_text(v), []).append(row)
    return groups


def split_names(values: List[Optional[str]]) -> Dict[Optional[str], str]:
    """Value -> file name without extension, no two of them the same on a system that ignores
    case ("AT" and "at" are one file on Windows and macOS). A value that can be a file name as it
    is keeps it; the others get a number where needed."""
    def same(name: str) -> str:
        return unicodedata.normalize("NFC", name.casefold())

    wanted = {v: "_empty" if v is None else _file_stem(v) for v in values}
    names: Dict[Optional[str], str] = {}
    taken = set()
    for v in values:
        if wanted[v] == v and same(v) not in taken:
            taken.add(same(v))
            names[v] = v
    for v in values:
        if v in names:
            continue
        name, n = wanted[v], 2
        while same(name) in taken:
            name, n = f"{wanted[v]}_{n}", n + 1
        taken.add(same(name))
        names[v] = name
    return names


def write_split(groups: Dict[Optional[str], List[Row]], column: str, folder: str, ext: str,
                render: Callable[[List[Row]], str], overwrite: bool, max_files: int,
                inputs: List[str]) -> None:
    """One file per group in `folder`. Everything that can be wrong is checked before the first
    file is written. What was written is reported on stderr."""
    if not groups:
        print("split: no rows, so no file was written.", file=sys.stderr)
        return
    if len(groups) > max_files:
        sys.exit(f"--split: column {column!r} has {len(groups):,} different values, which would be as "
                 f"many files. Nothing was written; pass --max-files {len(groups)} if you want them.")
    if os.path.lexists(folder) and not os.path.isdir(folder):
        sys.exit(f"--split writes several files, so -o must be a folder; {folder} is a file.")
    names = {v: f"{stem}.{ext}" for v, stem in split_names(list(groups)).items()}
    paths = {v: os.path.join(folder, name) for v, name in names.items()}
    there = [v for v, path in paths.items() if os.path.lexists(path)]
    for v in there:
        if any(os.path.exists(paths[v]) and os.path.samefile(paths[v], i) for i in inputs):
            sys.exit(f"--split: {paths[v]} is an input file and would be overwritten. "
                     "Nothing was written; choose another folder with -o.")
    if there and not overwrite:
        some = ", ".join(names[v] for v in there[:5]) + (", ..." if len(there) > 5 else "")
        sys.exit(f"--split: {_plural(len(there), 'file')} already in {folder}: {some}. "
                 "Nothing was written; choose another folder or pass --overwrite.")
    try:
        os.makedirs(folder, exist_ok=True)
        others = {n for n in os.listdir(folder) if n.lower().endswith("." + ext)}
        for v, rows in groups.items():
            text = render(rows)
            # "x" never replaces a file, should the system take two names for one after all.
            with open(paths[v], "w" if v in there else "x", encoding="utf-8") as f:
                f.write(text if text.endswith("\n") else text + "\n")
    except OSError as e:
        sys.exit(f"--split: cannot write {e.filename or folder}: {e.strerror}. "
                 "Files written before this one are complete.")

    print(f"split: {_plural(sum(map(len, groups.values())), 'row')} by {column!r} into "
          f"{_plural(len(groups), 'file')} in {folder}", file=sys.stderr)
    # A long list is cut; files that are not called like their value come first then.
    shown = list(groups)
    limit = 20
    if len(shown) > limit:
        shown.sort(key=lambda v: names[v] == f"{v}.{ext}")
    for v in shown[:limit]:
        note = "  (no value)" if v is None else ""
        if v is not None and names[v] != f"{v}.{ext}":
            note = f"  value {json.dumps(v if len(v) <= 100 else v[:100] + '...', ensure_ascii=False)}"
        print(f"  {names[v]}: {_plural(len(groups[v]), 'row')}{note}", file=sys.stderr)
    if len(shown) > limit:
        print(f"  and {len(shown) - limit:,} more", file=sys.stderr)
    old = others - {names[v] for v in there}
    if old:
        print(f"note: {folder} also holds {_plural(len(old), f'other .{ext} file')} that "
              "this run did not write.", file=sys.stderr)


# ── Writers ───────────────────────────────────────────────────────────────

def _all_keys(rows: List[Row]) -> List[str]:
    """Union of all keys preserving first-seen insertion order."""
    seen: Dict[str, None] = {}
    for row in rows:
        seen.update(dict.fromkeys(row))
    return list(seen)


def write_json(rows: List[Row], pretty: bool = False) -> str:
    return json.dumps(rows, indent=2 if pretty else None,
                      ensure_ascii=False, default=str)


def write_ndjson(rows: List[Row]) -> str:
    return "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in rows)


def _csv_cell(v: Any) -> Any:
    """One value as CSV cell: null -> empty, booleans as true/false (like every other writer),
    nested objects/arrays as JSON."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    return v


def write_csv(rows: List[Row], delimiter: str = ",", like: Optional[List[Row]] = None) -> str:
    """`like`: take the columns from these rows, so that several files get the same ones."""
    if not rows:
        return ""
    keys = _all_keys(like or rows)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=keys, delimiter=delimiter,
                       extrasaction="ignore", restval="", lineterminator="\n")
    w.writeheader()
    for row in rows:
        w.writerow({k: _csv_cell(v) for k, v in row.items()})
    return buf.getvalue()


def _sql_col_kinds(rows: List[Row]) -> Dict[str, str]:
    """Column -> one of the _TYPE_RANK kinds, the most general kind its values need."""
    seen: Dict[str, set] = {}
    for row in rows:
        for col, val in row.items():
            if val is None:
                continue
            if isinstance(val, bool):
                t = "boolean"
            elif isinstance(val, int):
                t = "integer"
            elif isinstance(val, float):
                t = "float"
            elif isinstance(val, str) and _is_date(val):
                t = "date"
            else:
                t = "text"
            seen.setdefault(col, set()).add(t)
    kinds = {}
    for col, ts in seen.items():
        # A date column that also holds numbers or booleans cannot be DATE: '5' is no date.
        if "date" in ts and len(ts) > 1:
            kinds[col] = "text"
        else:
            kinds[col] = max(ts, key=_TYPE_RANK.__getitem__)
    return kinds


def write_sql(rows: List[Row], table: str = "data",
              dialect: str = "sqlite", batch: int = 500, like: Optional[List[Row]] = None) -> str:
    """`like`: take the columns and their types from these rows, so that several files describe
    the same table."""
    if not rows:
        return f"-- No rows to insert into {table}\n"
    keys = _all_keys(like or rows)
    kinds = _sql_col_kinds(like or rows)
    types = {c: _SQL_TYPES[k][dialect] for c, k in kinds.items()}

    q = (lambda n: f"`{n}`") if dialect == "mysql" else (lambda n: f'"{n}"')

    def val(x: Any, kind: str) -> str:
        # Every value is written as a literal of its column's type, so the INSERTs load into
        # the table created above (PostgreSQL has no implicit int -> boolean cast, for one).
        if x is None:
            return "NULL"
        if kind in ("text", "date"):
            if isinstance(x, bool):
                s = "true" if x else "false"
            elif isinstance(x, (dict, list)):
                s = json.dumps(x, ensure_ascii=False, default=str)
            else:
                s = str(x)
            s = s.replace("'", "''")
            if dialect == "mysql":
                s = s.replace("\\", "\\\\")
            return f"'{s}'"
        if isinstance(x, bool):
            if dialect == "postgres" and kind == "boolean":
                return "TRUE" if x else "FALSE"
            return "1" if x else "0"
        return str(x)

    col_defs = ",\n  ".join(f"{q(c)} {types.get(c, 'TEXT')}" for c in keys)
    out = [f"CREATE TABLE IF NOT EXISTS {q(table)} (\n  {col_defs}\n);\n"]

    for i in range(0, len(rows), batch):
        chunk = rows[i: i + batch]
        cols  = ", ".join(q(c) for c in keys)
        vals  = ",\n  ".join(
            "(" + ", ".join(val(r.get(c), kinds.get(c, "text")) for c in keys) + ")"
            for r in chunk
        )
        out.append(f"\nINSERT INTO {q(table)} ({cols}) VALUES\n  {vals};")

    return "\n".join(out) + "\n"


def write_markdown(rows: List[Row], like: Optional[List[Row]] = None) -> str:
    """`like`: take the columns from these rows, so that several files get the same ones."""
    if not rows:
        return "_No data_\n"
    keys = _all_keys(like or rows)

    def cell(x: Any) -> str:
        if x is None:
            return ""
        if isinstance(x, bool):
            return "true" if x else "false"
        s = json.dumps(x, ensure_ascii=False, default=str) if isinstance(x, (dict, list)) else str(x)
        return s.replace("|", "\\|").replace("\n", " ").replace("\r", "")

    header = "| " + " | ".join(cell(k) for k in keys) + " |"
    sep    = "| " + " | ".join("---" for _ in keys)   + " |"
    body   = ["| " + " | ".join(cell(r.get(k)) for k in keys) + " |" for r in rows]
    return "\n".join([header, sep] + body) + "\n"


def write_yaml(rows: List[Row]) -> str:
    if _HAS_YAML:
        return _yaml.dump(rows, allow_unicode=True,
                          default_flow_style=False, sort_keys=False)
    # Minimal stdlib fallback (flat dicts only; install PyYAML for full support)
    lines = []
    _NEEDS_QUOTE = set(':#{}&*!|>\'"%@`')
    for row in rows:
        lines.append("-")
        for k, v in row.items():
            if v is None:
                lines.append(f"  {k}: null")
            elif isinstance(v, bool):
                lines.append(f"  {k}: {'true' if v else 'false'}")
            elif isinstance(v, (int, float)):
                lines.append(f"  {k}: {v}")
            elif isinstance(v, (dict, list)):
                lines.append(f"  {k}: {json.dumps(v, ensure_ascii=False)}")
            else:
                s = str(v)
                if any(c in s for c in _NEEDS_QUOTE) or s[:1] in "-?" or "\n" in s:
                    lines.append(f"  {k}: {json.dumps(s)}")
                else:
                    lines.append(f"  {k}: {s}")
    return "\n".join(lines) + "\n"


_TOML_ESC = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f"}


def _toml_str(s: str) -> str:
    """TOML basic string: escapes quotes, backslashes, newlines and other control characters."""
    return '"' + "".join(
        _TOML_ESC.get(ch) or (f"\\u{ord(ch):04x}" if ord(ch) < 0x20 or ord(ch) == 0x7F else ch)
        for ch in s
    ) + '"'


def _toml_val(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v:
            return "nan"
        if v in (float("inf"), float("-inf")):
            return "inf" if v > 0 else "-inf"
        return repr(v)
    if isinstance(v, list):  # TOML has no null: drop them
        return "[" + ", ".join(_toml_val(x) for x in v if x is not None) + "]"
    if isinstance(v, dict):  # inline table: key = value, not JSON's "key": value
        return "{" + ", ".join(f"{_toml_str(str(k))} = {_toml_val(x)}"
                               for k, x in v.items() if x is not None) + "}"
    return _toml_str(str(v))


def write_toml(rows: List[Row]) -> str:
    """Emit rows as TOML array of tables ([[record]]). Null values are omitted (TOML 1.0 has no null)."""
    lines = []
    for row in rows:
        lines.append("[[record]]")
        for k, v in row.items():
            if v is not None:
                lines.append(f"{_toml_str(str(k))} = {_toml_val(v)}")
        lines.append("")
    return "\n".join(lines)


# ── CLI ───────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="transform.py",
        description="Convert data between CSV, JSON, SQL, YAML, Markdown, TOML, NDJSON.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  transform.py data.csv --to json --pretty
  transform.py data.json --to sql --table users --dialect postgres
  transform.py data.csv --to markdown
  transform.py nested.json --to csv --flatten --sep .
  transform.py orders.json --to csv --explode items
  transform.py data.csv --to yaml --null-values "N/A,#N/A,unknown"
  cat records.ndjson | transform.py --from ndjson --to csv
  transform.py big.csv --to ndjson --stream
  transform.py data.csv --to sql --batch 1000 -o seed.sql
  transform.py orders.csv --to csv --where "total>=100" --sort total:desc --select id,total
  transform.py orders.csv --to csv --join customers.json --on customer_id=id --how left
  transform.py orders.csv --to csv --split country -o by-country/
        """,
    )
    p.add_argument("input", nargs="?", default="-",
                   help="Input file path (default: stdin)")
    p.add_argument("--to", required=True,
                   choices=["json","ndjson","csv","tsv","sql","yaml","markdown","md","toml"],
                   help="Output format")
    p.add_argument("--from", dest="from_fmt",
                   choices=["csv","tsv","json","ndjson","yaml","toml","markdown","md"],
                   help="Force input format (auto-detected from extension otherwise)")
    p.add_argument("--table",    default="data",
                   help="SQL table name (default: data)")
    p.add_argument("--dialect",  default="sqlite",
                   choices=["sqlite","mysql","postgres"],
                   help="SQL dialect (default: sqlite)")
    p.add_argument("--batch",    type=int, default=500,
                   help="Rows per SQL INSERT statement (default: 500)")
    p.add_argument("--delimiter", default=",",
                   help="Input CSV field delimiter (default: ,)")
    p.add_argument("--out-delimiter", default=",",
                   help="Output CSV field delimiter (default: ,)")
    p.add_argument("--no-header", action="store_true",
                   help="Input CSV has no header row (columns named col0, col1, …)")
    p.add_argument("--md-table", type=int, default=None, metavar="N",
                   help="Markdown input: read the Nth table (default: the first)")
    p.add_argument("--null-values", default=_DEFAULT_NULLS,
                   help="Comma-separated list of strings to treat as NULL")
    p.add_argument("--flatten", action="store_true",
                   help="Recursively flatten nested JSON objects")
    p.add_argument("--sep", default="__",
                   help="Key-path separator when flattening (default: __)")
    p.add_argument("--explode", metavar="FIELD",
                   help="Expand an array field: one output row per element")
    p.add_argument("--where", metavar="COND", action="append", default=[],
                   help="Keep rows that match, e.g. \"total>=100\" (= != < <= > >=, ~ contains; "
                        "\"city=\" is empty); repeat it to require several conditions")
    p.add_argument("--sort", metavar="COLS",
                   help="Sort by columns, e.g. total:desc,name; empty values come last")
    p.add_argument("--select", metavar="COLS",
                   help="Write only these columns, in this order, e.g. id,name")
    p.add_argument("--rename", metavar="OLD=NEW",
                   help="Rename columns, e.g. id=customer_id,zip=postcode")
    p.add_argument("--join", metavar="FILE",
                   help="Add the columns of a second file (any input format, known by its "
                        "extension) where the key in --on is the same")
    p.add_argument("--on", metavar="COLS",
                   help="Key for --join, e.g. id, or customer_id=id if the second file names it "
                        "differently; several with commas")
    p.add_argument("--how", choices=["inner", "left"], default=None,
                   help="--join: inner keeps rows with a partner (default), left keeps every row "
                        "of the input")
    p.add_argument("--split", metavar="COL",
                   help="Write one file per value of this column into the folder given with -o")
    p.add_argument("--overwrite", action="store_true",
                   help="--split: replace files that are already in the folder")
    p.add_argument("--max-files", type=int, default=None, metavar="N",
                   help=f"--split: stop if there would be more files than this (default: {_MAX_FILES})")
    p.add_argument("--no-infer", action="store_true",
                   help="Keep all values as strings; skip type inference")
    p.add_argument("--stream", action="store_true",
                   help="Stream output without loading entire file into memory")
    p.add_argument("--pretty", action="store_true",
                   help="Pretty-print JSON output with 2-space indent")
    p.add_argument("--encoding", default=None,
                   help="Force input encoding (default: auto-detect UTF-8 / Latin-1)")
    p.add_argument("-o", "--output", default=None,
                   help="Write output to this file instead of stdout (with --split: to this folder)")
    return p


def _read_other(path: str, args: argparse.Namespace, nulls: frozenset) -> tuple:
    """The rows of the --join file, and whether their strings are cells without a type yet."""
    try:
        with open(path, "rb") as f:
            f.read().decode("utf-8")
        enc = "utf-8-sig"
    except UnicodeDecodeError:
        enc = args.encoding or "latin-1"
    except OSError as e:
        sys.exit(f"--join: cannot read {path}: {e.strerror}")
    fmt = _detect_format(path)
    if fmt in ("csv", "tsv"):
        rows = read_csv(path, delimiter="\t" if fmt == "tsv" else args.delimiter,
                        infer=False, encoding=enc)
    else:
        rows = {"json": read_json, "ndjson": read_ndjson, "yaml": read_yaml, "toml": read_toml,
                "markdown": read_markdown}[fmt](path, encoding=enc)
    if args.flatten:
        rows = (flatten(r, sep=args.sep) for r in rows)
    return list(rows), fmt in ("csv", "tsv", "markdown") and not args.no_infer


def main() -> None:
    # Ensure UTF-8 output on Windows (avoids cp1252 encoding errors)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # messages quote the data

    args = _build_parser().parse_args()

    # ── Resolve source & encoding
    src = None if args.input == "-" else args.input
    enc = args.encoding or (_detect_encoding(src) if src else "utf-8-sig")
    if src is None and hasattr(sys.stdin, "reconfigure"):
        # Windows decodes a pipe with the ANSI code page: "Zürich" arrived as "ZÃ¼rich".
        sys.stdin.reconfigure(encoding=enc, errors="strict", newline="")

    from_fmt  = args.from_fmt or _detect_format(src)
    from_fmt  = {"md": "markdown"}.get(from_fmt, from_fmt)
    to_fmt    = {"md": "markdown"}.get(args.to, args.to)
    out_delim = "\t" if args.to == "tsv" else args.out_delimiter

    nulls  = frozenset(args.null_values.split(","))
    infer  = not args.no_infer
    source = sys.stdin if src is None else src
    streaming = args.stream and to_fmt in ("ndjson", "csv", "tsv")

    where  = [parse_where(w) for w in args.where]
    sort   = parse_sort(args.sort) if args.sort is not None else []
    select = _names(args.select, "--select") if args.select is not None else []
    rename = parse_rename(args.rename) if args.rename is not None else {}
    if sort and streaming:
        sys.exit("--sort needs all rows in memory; run it without --stream.")
    if args.join is None and (args.on is not None or args.how):
        sys.exit("--on and --how belong to --join FILE.")
    if args.join is not None and args.on is None:
        sys.exit("--join needs the key column: --on id, or --on customer_id=id.")
    if args.join is not None and streaming:
        sys.exit("--join needs all rows in memory; run it without --stream.")
    if args.split is None and (args.overwrite or args.max_files is not None):
        sys.exit("--overwrite and --max-files belong to --split COLUMN.")
    if args.split is not None and not args.output:
        sys.exit("--split writes several files: name a folder for them with -o.")
    if args.split is not None and streaming:
        sys.exit("--split needs all rows in memory; run it without --stream.")
    on = parse_on(args.on) if args.join is not None else []
    cells = infer and from_fmt in ("csv", "tsv", "markdown")
    if args.join is not None:
        infer = False  # join() decides the types, because the key's depends on both files

    # ── Read
    if from_fmt in ("csv", "tsv"):
        delim = "\t" if from_fmt == "tsv" else args.delimiter
        # Without --stream all rows are in memory anyway, so types are decided per column;
        # --stream cannot look ahead and types each value on its own.
        rows_iter: Iterator[Row] = read_csv(
            source, delimiter=delim,
            has_header=not args.no_header,
            nulls=nulls, infer=infer and streaming, encoding=enc,
        )
        if infer and not streaming:
            rows_iter = iter(infer_columns(list(rows_iter), nulls))
    elif from_fmt == "json":
        rows_iter = read_json(source, encoding=enc)
    elif from_fmt == "ndjson":
        rows_iter = read_ndjson(source, encoding=enc)
    elif from_fmt == "yaml":
        rows_iter = read_yaml(source, encoding=enc)
    elif from_fmt == "toml":
        rows_iter = read_toml(source, encoding=enc)
    elif from_fmt == "markdown":
        # Cells are text, as in CSV, and get the same types per column.
        rows_iter = read_markdown(source, encoding=enc, number=args.md_table)
        if infer:
            rows_iter = iter(infer_columns(list(rows_iter), nulls))
    else:
        sys.exit(f"Unsupported input format: {from_fmt!r}")

    # ── Transform (explode first: flatten() turns arrays into JSON strings)
    if args.explode:
        rows_iter = explode(rows_iter, args.explode, sep=args.sep)
    if args.flatten:
        rows_iter = (flatten(r, sep=args.sep) for r in rows_iter)
    if args.join is not None:
        other, other_cells = _read_other(args.join, args, nulls)
        names = (os.path.basename(src) if src else "the input", os.path.basename(args.join))
        rows_iter = iter(join(list(rows_iter), other, on, args.how or "inner", nulls,
                              (cells, other_cells), names))
    split_values: List[Any] = []
    if where or sort or select or rename or args.split is not None:
        rows_iter = shape(rows_iter, where, sort, select, rename, nulls, args.split, split_values)

    # ── Write
    if streaming:
        # True streaming path: rows go to the output as they are read, nothing is collected.
        # (JSON, YAML, TOML and Markdown input are still parsed as a whole; CSV/TSV/NDJSON input is streamed.)
        out = open(args.output, "w", encoding="utf-8") if args.output else sys.stdout
        written = 0
        try:
            if to_fmt == "ndjson":
                for i, row in enumerate(rows_iter):
                    line = ("\n" if i else "") + json.dumps(row, ensure_ascii=False, default=str)
                    out.write(line)
                    written += len(line)
                if written:
                    out.write("\n")
            else:
                writer = None
                dropped: Dict[str, None] = {}
                for row in rows_iter:
                    if writer is None:
                        writer = csv.DictWriter(
                            out, fieldnames=list(row.keys()),
                            delimiter=out_delim, extrasaction="ignore",
                            restval="", lineterminator="\n",
                        )
                        writer.writeheader()
                    dropped.update(dict.fromkeys(k for k in row if k not in writer.fieldnames))
                    writer.writerow({k: _csv_cell(v) for k, v in row.items()})
                    written += 1
                if dropped:
                    print("warning: --stream takes the columns from the first row; these later "
                          f"columns were dropped: {', '.join(map(str, dropped))}. "
                          "Run without --stream to keep all columns.", file=sys.stderr)
        finally:
            if args.output:
                out.close()
        if args.output:
            print(f"✓  Streamed {written:,} {'chars' if to_fmt == 'ndjson' else 'rows'} → {args.output}",
                  file=sys.stderr)
        return
    else:
        rows: List[Row] = list(rows_iter)

        def render(part: List[Row]) -> str:
            # Files made by --split share the columns and SQL types of all rows, so they load
            # into one table.
            if to_fmt == "json":
                return write_json(part, pretty=args.pretty)
            if to_fmt == "ndjson":
                return write_ndjson(part)
            if to_fmt in ("csv", "tsv"):
                return write_csv(part, delimiter=out_delim, like=rows)
            if to_fmt == "sql":
                return write_sql(part, table=args.table, dialect=args.dialect,
                                 batch=args.batch, like=rows)
            if to_fmt == "markdown":
                return write_markdown(part, like=rows)
            if to_fmt == "yaml":
                return write_yaml(part)
            return write_toml(part)

        if args.split is not None:
            write_split(split_groups(rows, split_values, args.split), args.split, args.output,
                        _EXTENSIONS.get(to_fmt, args.to), render, args.overwrite,
                        _MAX_FILES if args.max_files is None else args.max_files,
                        [f for f in (src, args.join) if f])
            return
        result = render(rows)

    # ── Emit
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(result)
        print(f"✓  Written {len(result):,} chars → {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(result)
        if result and not result.endswith("\n"):
            sys.stdout.write("\n")


if __name__ == "__main__":
    try:
        main()
    except UnicodeDecodeError as e:
        sys.exit(f"The input is not valid {e.encoding}. Pass its encoding, e.g. --encoding cp1252.")
