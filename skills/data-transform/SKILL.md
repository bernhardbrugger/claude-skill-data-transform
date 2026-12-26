---
name: data-transform
description: >
  This skill should be used when the user asks to "convert CSV to JSON", "transform data to SQL",
  "turn JSON into a table", "flatten nested JSON", "convert to YAML", "generate INSERT statements",
  "parse and reshape data", "normalize my CSV", "export data as markdown table", "convert
  spreadsheet data", "transform my data format", "change file format", "convert NDJSON to CSV",
  "explode array field", "filter / sort these rows", "keep only these columns", "rename the columns", "join / merge these two files", "look up the names from the other file", "split this file by country", "one file per customer", or mentions converting between data formats like CSV, JSON, SQL, YAML,
  TSV, Markdown tables, TOML, or NDJSON. Also use this skill when the user asks to
  "infer schema from data", "detect column types", "what columns are in this file",
  "generate CREATE TABLE from my data", "find null values", or "validate data structure".
  Use this skill any time a user pastes data and wants it in a different format — even if they
  just say "can you turn this into JSON" or "make this a table" without naming a specific format.
version: 1.1.0
---

# Data Transform

Convert CSV, TSV, JSON, NDJSON, YAML, TOML and Markdown tables (input) into any of CSV, TSV, JSON, NDJSON, SQL,
YAML, Markdown tables and TOML (output) with two bundled Python scripts. XML is
not accepted as input. Handles encoding detection, type inference, null
normalization, nested-object flattening, array explosion, and large-file streaming. Only the
standard library is needed, except that reading YAML requires `pip install pyyaml` and reading
TOML before Python 3.11 requires `pip install tomli`.

## Quick Start

```bash
# Basic conversion
python scripts/transform.py data.csv --to json
python scripts/transform.py data.json --to sql --table users
python scripts/transform.py data.csv --to markdown

# Flatten nested JSON before converting to CSV
python scripts/transform.py nested.json --to csv --flatten

# Explode an array field (one row per element)
python scripts/transform.py orders.json --to csv --explode items

# Pick rows and columns (filter, sort, select, rename; always quote --where)
python scripts/transform.py orders.csv --to csv --where "total>=100" --sort total:desc --select id,total

# Join a second file on a key (reports on stderr which keys found no partner)
python scripts/transform.py orders.csv --to csv --join customers.json --on customer_id=id

# One file per value of a column, into a folder (reports on stderr which file holds what)
python scripts/transform.py orders.csv --to csv --split country -o by-country

# Understand your data first
python scripts/infer_schema.py data.csv --output summary

# Stream a large file without loading it all into memory
python scripts/transform.py big.csv --to ndjson --stream

# Pipe from stdin
cat records.ndjson | python scripts/transform.py --from ndjson --to csv
```

## Format Support Matrix

| From \ To  | CSV | JSON | NDJSON | SQL | YAML | Markdown | TOML |
|------------|:---:|:----:|:------:|:---:|:----:|:--------:|:----:|
| CSV / TSV  |  ✓  |  ✓   |   ✓    |  ✓  |  ✓   |    ✓     |  ✓   |
| JSON       |  ✓  |  ✓   |   ✓    |  ✓  |  ✓   |    ✓     |  ✓   |
| NDJSON     |  ✓  |  ✓   |   ✓    |  ✓  |  ✓   |    ✓     |  ✓   |
| YAML       |  ✓  |  ✓   |   ✓    |  ✓  |  ✓   |    ✓     |  ✓   |
| TOML       |  ✓  |  ✓   |   ✓    |  ✓  |  ✓   |    ✓     |  ✓   |
| Markdown   |  ✓  |  ✓   |   ✓    |  ✓  |  ✓   |    ✓     |  ✓   |

## Key Options: transform.py

| Flag | Default | Purpose |
|------|---------|---------|
| `--to` | *(required)* | Output format: `json` `ndjson` `csv` `tsv` `sql` `yaml` `markdown` `toml` |
| `--from` | auto | Force input format when piping stdin |
| `--table` | `data` | Table name for SQL output |
| `--dialect` | `sqlite` | SQL dialect: `sqlite` `mysql` `postgres` |
| `--batch` | `500` | Rows per SQL INSERT statement |
| `--delimiter` | `,` | Input CSV field delimiter |
| `--no-header` | false | Input CSV has no header row |
| `--md-table N` | first | Markdown input: read the Nth table of the file |
| `--null-values` | `null,NULL,N/A,…` | Comma-separated strings to treat as NULL |
| `--flatten` | false | Recursively flatten nested JSON objects |
| `--sep` | `__` | Key separator for flattened paths (e.g. `address__city`) |
| `--explode FIELD` | — | Expand array field: one row per element. Also accepts a nested path (`user__tags` or `user.tags`); an empty array keeps the row with the field set to null. Runs before `--flatten` |
| `--where COND` | — | Keep rows that match `COLUMN OP VALUE`, OP one of `=` `!=` `<` `<=` `>` `>=` `~` (contains, any case). Repeat it: all conditions must match. `city=` means empty |
| `--sort COLS` | — | Sort by columns, e.g. `total:desc,name`. Empty values come last. Not with `--stream` |
| `--select COLS` | all | Write only these columns, in this order; a column that a row lacks is null |
| `--rename OLD=NEW` | — | Rename columns, e.g. `id=order,zip=postcode` |
| `--join FILE` | — | Add the columns of a second file (any input format, known by its extension) where the key is the same. Not with `--stream` |
| `--on COLS` | — | Key for `--join`: `id`, or `customer_id=id` if the second file names it differently; several with commas |
| `--how` | `inner` | `inner` keeps rows with a partner, `left` keeps every row of the input |
| `--split COL` | — | Write one file per value of this column into the folder given with `-o`. Not with `--stream` |
| `--overwrite` | false | With `--split`: replace files that are already in the folder |
| `--max-files N` | `1000` | With `--split`: stop before writing if there would be more files |
| `--no-infer` | false | Keep all values as strings (skip type inference) |
| `--stream` | false | Write rows as they are read (CSV/TSV/NDJSON output). CSV/TSV/NDJSON input is read row by row; JSON/YAML/TOML/Markdown input is still parsed whole. CSV columns come from the first row (a warning lists columns dropped later) |
| `--pretty` | false | Pretty-print JSON output |
| `--encoding` | auto | Force input encoding (e.g. `latin-1`, `cp1252`) |
| `-o FILE` | stdout | Write output to file instead of stdout; with `--split` the folder |

## Key Options: infer_schema.py

| Flag | Default | Purpose |
|------|---------|---------|
| `--output` | `json-schema` | Output mode: `json-schema` `sql` `summary` |
| `--table` | `data` | Table name for SQL output |
| `--sample` | `1000` | Max rows to analyze |
| `--enum-threshold` | `20` | Max unique values before dropping enum detection |
| `--md-table N` | first | Markdown input: read the Nth table of the file |

CSV and Markdown cells are parsed into numbers, booleans and dates; JSON, NDJSON and TOML values keep their
type (`"5"` stays a string), as they do in `transform.py`'s output.

## Recommended Workflow for Unknown Data

Run these three commands in sequence before committing to a conversion:

```bash
# 1. Inspect what you have
python scripts/infer_schema.py myfile.csv --output summary

# 2. Preview the conversion
python scripts/transform.py myfile.csv --to markdown | head -20

# 3. Run the real conversion
python scripts/transform.py myfile.csv --to json --pretty -o output.json
```

## Handling Common Edge Cases

**Encoding problems** — The script auto-detects UTF-8 and Latin-1. For Windows
files, pass `--encoding cp1252`. For UTF-8 with BOM, the auto-detector handles it.

**Semicolon-delimited CSV** (common in European Excel exports) — pass `--delimiter ";"`.

**Custom null values** — extend the default list: `--null-values "null,NULL,N/A,#N/A,-,unknown"`.

**Numbers stored as strings** — type inference is on by default; pass `--no-infer` to
keep everything as string (useful before a SQL COPY load where the schema is already defined).

**Nested JSON to SQL** — chain `--flatten` with `--to sql` to produce a flat table with
double-underscore column names (`address__city`, `address__zip`).

**One row per order item** — use `--explode items` where `items` is the array field name.

**Only some rows or columns** — `--where`, `--sort`, `--select` and `--rename` run in this order, after
`--explode` and `--flatten`. All of them take the names before renaming (after `--flatten`: `address__city`).
Quote conditions (`--where "total>=100"`): an unquoted `>` writes a file. A row with an empty cell never
matches `<` or `>`. Text and numbers are not compared by `<` or `>`: the run stops with a message. To compare a
text column of equal length such as ZIP codes, quote the value inside the condition: `--where 'zip>="50000"'`.
A name that contains a comma goes in double quotes: `--select '"last, first",id'`.

**Joining two files** — read the report on stderr and tell the user about it: how many rows found a
partner, which keys exist in only one file, and keys with several partners (these multiply rows, so sums over
the input's columns are too high afterwards). Keys must be equal including case and blanks; the key's type is
decided over both files. The join runs after `--explode` and `--flatten` and before `--where`, `--sort`,
`--select` and `--rename`, which can use the joined columns. `--flatten`, `--delimiter`, `--null-values` and
`--no-infer` apply to both files, `--encoding` to the second one only if it is not UTF-8; `--from`,
`--no-header`, `--md-table` and `--explode` apply to the first file only.

**One file per value** — `--split` runs last and takes the column's name before `--rename`; the column may be
missing from `--select`. Read the report on stderr and tell the user which files are not called like their value
(`a/b` is in `a_b.csv`, `at` in `at_2.csv` next to `AT.csv`) and that rows without a value are in `_empty`. If the
run stops because files are already there, ask before passing `--overwrite`, or use a new folder. Values are the
converted ones: the default null list turns `NA` (Namibia) into an empty value; pass `--null-values ""` for country codes.

**TOML config files** — a file with only `[[record]]` tables gives one row per table. Any other
document is one row; use `--explode server` to get one row per `[[server]]`.

**A table pasted as Markdown** — save it as `.md` or pipe it with `--from md`. Text around the table is
skipped. If the script warns that there are several tables, choose one with `--md-table N`. Formatting
in cells (`**bold**`, links) is kept as written.

**Files > 100 MB** — use `--stream` with NDJSON/CSV input and NDJSON/CSV output. Convert big JSON arrays to NDJSON first, because JSON input is parsed as a whole.

**PostgreSQL COPY format** — use `--dialect postgres` with `--to csv` then import with
`\COPY tablename FROM 'file.csv' CSV HEADER;`.

## Type Inference Rules

When `--no-infer` is not set, string values are parsed in this order:

1. **NULL** — value is in the `--null-values` list or is an empty string → `None`
2. **Boolean** — case-insensitive `true/false/yes/no/on/off` → `True`/`False`
3. **Integer** — plain ASCII digits, optional sign, no leading zeros (`007` and ZIP codes like `01234` stay strings, as does `1_000`) → `int`
4. **Float** — decimal or scientific notation (`41.5`, `1e5`, `.5`) → `float`. `nan` and `inf` stay strings, because they are not valid JSON numbers
5. **String** — everything else

Types are decided per column: if a column's values come out as different kinds (a ZIP
column with `01067` and `80331`, an answer column with `yes` and `maybe`), the whole column
stays text. Integers and floats count as one kind. With `--stream` each value is typed on
its own, because the script cannot look ahead.

SQL output promotes types per column: if a column has mixed int and float values,
the whole column becomes REAL/DOUBLE.

ISO dates that name a real day (`2024-01-31`) become `DATE` in PostgreSQL and MySQL output
(`TEXT` in SQLite), unless the column also holds other values. Other spellings (`01/31/2024`,
`2024/01/31`) and impossible days (`2024-02-30`) stay `TEXT`: MySQL rejects them in a `DATE`
column and PostgreSQL reads `01/02/2024` by its `DateStyle` setting. Convert such columns to
ISO first if you want `DATE`. `infer_schema.py` uses the same rule: type `date` in the summary,
`DATE` in its SQL, and `format: date` in the JSON Schema.

## Additional Resources

### Reference Files

- **`references/format-specs.md`** — Per-format edge cases: CSV quirks, JSON
  null handling, SQL dialect differences, YAML boolean gotchas, encoding notes.
- **`references/transform-patterns.md`** — Ready-to-run recipes: normalizing
  API responses, log analysis, database seed data, pivot-style reshaping, joining two
  CSVs, batch processing a directory of files.

### Scripts

- **`scripts/transform.py`** — Main conversion engine. Run with `--help` for full usage.
- **`scripts/infer_schema.py`** — Schema inference. Outputs JSON Schema draft-07,
  SQL DDL, or a human-readable column summary with type, nullability, and sample values.
