# data-transform — Claude Code Skill

[![CI](https://github.com/bernhardbrugger/claude-skill-data-transform/actions/workflows/ci.yml/badge.svg)](https://github.com/bernhardbrugger/claude-skill-data-transform/actions/workflows/ci.yml)

**Convert data between any format with a single command.**

CSV · JSON · SQL · YAML · Markdown · TOML · TSV · NDJSON

---

## See it work

`customers.csv`:

```csv
id,name,zip,signup,active,score
1,Anna,01067,2024-03-01,true,4.5
2,Ben,80331,2024-03-15,false,N/A
3,Clara,10115,,true,3
```

```bash
python skills/data-transform/scripts/transform.py customers.csv --to sql --table customers --dialect postgres
```

```sql
CREATE TABLE IF NOT EXISTS "customers" (
  "id" INTEGER,
  "name" TEXT,
  "zip" TEXT,
  "signup" DATE,
  "active" BOOLEAN,
  "score" DOUBLE PRECISION
);


INSERT INTO "customers" ("id", "name", "zip", "signup", "active", "score") VALUES
  (1, 'Anna', '01067', '2024-03-01', TRUE, 4.5),
  (2, 'Ben', '80331', '2024-03-15', FALSE, NULL),
  (3, 'Clara', '10115', NULL, TRUE, 3);
```

The ZIP code keeps its leading zero, `N/A` and the empty cell become `NULL`, and every value is written as a literal of its column's SQL type.

```bash
python skills/data-transform/scripts/infer_schema.py customers.csv --output summary
```

```
  File    : customers.csv
  Rows    : 3
  Columns : 6

  Column                         Type       Fill%    Unique     Samples / Enum
  --------------------------------------------------------------------------------
  id                             integer    100%     3          enum: 1 | 2 | 3
  name                           string     100%     3          enum: Anna | Ben | Clara
  zip                            string     100%     3          enum: 01067 | 10115 | 80331
  signup                         date       67%      2          enum: 2024-03-01 | 2024-03-15
  active                         boolean    100%     2          enum: false | true
  score                          number     67%      2          enum: 3 | 4.5
```

---

## What it does

This Claude Code skill gives Claude two powerful Python scripts and expert knowledge to handle any data conversion task — reliably, every time, without re-inventing the logic from scratch:

| You ask Claude… | What happens |
|-----------------|--------------|
| "Convert this CSV to JSON" | Runs `transform.py data.csv --to json` |
| "Turn my JSON into SQL INSERT statements" | Runs `transform.py data.json --to sql --table users` |
| "Flatten this nested JSON and export to CSV" | Runs `transform.py api.json --to csv --flatten` |
| "What columns and types are in my data file?" | Runs `infer_schema.py data.csv --output summary` |
| "Generate a CREATE TABLE for this CSV" | Runs `infer_schema.py data.csv --output sql` |
| "Add the customer names to these orders" | Runs `transform.py orders.csv --to csv --join customers.csv --on customer_id=id` |
| "Give me one file per country" | Runs `transform.py orders.csv --to csv --split country -o by-country/` |
| "Make this a markdown table" | Runs `transform.py data.csv --to markdown` |

**No external dependencies for CSV, TSV, JSON and NDJSON.** Pure Python 3.8+ stdlib; reading YAML needs `pip install pyyaml`, and reading TOML on Python 3.8–3.10 needs `pip install tomli`.

---

## Format Support

| From \ To  | CSV | JSON | NDJSON | SQL | YAML | Markdown | TOML |
|------------|:---:|:----:|:------:|:---:|:----:|:--------:|:----:|
| CSV / TSV  | ✓   | ✓    | ✓      | ✓   | ✓    | ✓        | ✓    |
| JSON       | ✓   | ✓    | ✓      | ✓   | ✓    | ✓        | ✓    |
| NDJSON     | ✓   | ✓    | ✓      | ✓   | ✓    | ✓        | ✓    |
| YAML       | ✓   | ✓    | ✓      | ✓   | ✓    | ✓        | ✓    |
| TOML       | ✓   | ✓    | ✓      | ✓   | ✓    | ✓        | ✓    |
| Markdown   | ✓   | ✓    | ✓      | ✓   | ✓    | ✓        | ✓    |

Every cell is checked by the test suite (reading YAML needs PyYAML, reading TOML needs Python 3.11+ or `pip install tomli`; TSV output is `--to tsv`). Markdown input means a pipe table in the file; the text around it is skipped. XML is not accepted as input; a file with an unknown extension is refused with a message instead of being read as CSV (use `--from` to force a format).

---

## Installation

### Option A — Install as a Claude Code plugin (recommended)

```bash
# Clone the repo
git clone https://github.com/bernhardbrugger/claude-skill-data-transform.git

# Register with Claude Code
claude plugin add ./claude-skill-data-transform
```

### Option B — Manual install

Copy the plugin folder into your Claude Code plugins directory:

```bash
cp -r claude-skill-data-transform ~/.claude/plugins/data-transform
```

### Option C — Use scripts standalone

The scripts work on their own without Claude:

```bash
python skills/data-transform/scripts/transform.py data.csv --to json
python skills/data-transform/scripts/infer_schema.py data.csv --output summary
```

---

## Quick Examples

### Basic conversions
```bash
# CSV → JSON
python transform.py data.csv --to json --pretty

# JSON → SQL (PostgreSQL)
python transform.py data.json --to sql --table users --dialect postgres

# CSV → Markdown table
python transform.py data.csv --to markdown

# NDJSON logs → CSV (.log is no known extension, so name the format)
python transform.py app.log --from ndjson --to csv

# TOML → JSON; a config with several tables is one row, --explode splits an array of tables
python transform.py servers.toml --to json --explode server

# Table in a README or a pasted chat answer → CSV (--md-table 2 for the second table)
python transform.py notes.md --to csv

# Pipe from stdin
cat records.ndjson | python transform.py --from ndjson --to csv
```

### Nested JSON
```bash
# Flatten nested objects before converting to CSV
python transform.py api_response.json --to csv --flatten

# Explode array field: one row per item
python transform.py orders.json --to csv --explode items
```

### Pick rows and columns
```bash
# Paid orders from 100 up, largest first, two columns with new names
python transform.py orders.csv --to csv --where "total>=100" --where paid=true \
  --sort total:desc --select id,total --rename id=order,total=amount

# Rows without a city; rows whose city contains "wien" (upper or lower case)
python transform.py orders.csv --to markdown --where "city="
python transform.py orders.csv --to markdown --where "city~wien"
```
Put a `--where` condition in quotes, because the shell reads `>` and `<` as redirection. Several conditions must all match. Numbers compare as numbers and ISO dates by day. A comparison that makes no sense (`zip>50000` when the ZIP codes are text) stops with a message instead of leaving rows out, and so does a column name that does not exist.

### Join two files
```bash
# Add the customer columns to each order; the key has another name in the second file
python transform.py orders.csv --to csv --join customers.json --on customer_id=id

# Keep orders without a customer too (their new columns stay empty); a key of two columns
python transform.py orders.csv --to csv --join prices.csv --on sku,country --how left
```
With the five orders and three customers below, the first command prints the joined rows and, on stderr, what found no partner:

```
$ cat orders.csv              $ cat customers.json
order,customer_id,total       [{"id": 7, "name": "Anna"},
1,7,120.50                     {"id": 9, "name": "Ben"},
2,9,80                         {"id": 10, "name": "Clara"}]
3,7,15
4,12,40
5,,9.99

order,customer_id,total,name
1,7,120.5,Anna
2,9,80,Ben
3,7,15,Anna

join: 3 of 5 rows of orders.csv found a partner in customers.json; 2 left out; 3 rows in the result.
  1 key only in orders.csv: 12
  1 row of orders.csv without a key
  1 key only in customers.json: 10
```
The two files may have different formats. The type of the key is decided over both files, so the ZIP code `80331` matches even if only one file also holds `01067`. An empty key matches nothing. A key that occurs several times in the second file gives one row each, and the report says so. A column name that both files use gets a number (`name_2`) and a warning. Limits: keys must be equal, including case and blanks (text keys are in quotes in the report, so a stray blank shows); both files are read into memory (no `--stream`); the second file needs a header line and an extension that tells its format.

### One file per value
```bash
# One CSV per country, in the folder by-country (made if it is missing)
python transform.py orders.csv --to csv --split country -o by-country
```
```
$ cat orders.csv
id,country,total
1,AT,120.50
2,DE,80
3,at,15
4,,40
5,Bosnia/Herzegovina,9.99
6,AT,12

split: 6 rows by 'country' into 5 files in by-country
  AT.csv: 2 rows
  DE.csv: 1 row
  at_2.csv: 1 row  value "at"
  _empty.csv: 1 row  (no value)
  Bosnia_Herzegovina.csv: 1 row  value "Bosnia/Herzegovina"
```
Characters that a file name cannot have on Windows, macOS or Linux become `_`, and values that would share a file (`AT` and `at` on Windows) get a number, so no row is lost; the report names every file that is not called like its value (in a list of more than 20 files those come first, and the list is cut at 20). Files that are already in the folder are not touched: the run stops before it writes anything, unless you pass `--overwrite`. An input file is never replaced. Every file has the same columns and SQL types, so the files of `--to sql` load into one table.

Limits: all rows are read into memory (no `--stream`); more than 1,000 files need `--max-files N`; values are the converted ones, so with the default null list Namibia's `NA` counts as empty (pass `--null-values ""` to keep it).

### Schema inference
```bash
# Human-readable column summary
python infer_schema.py data.csv --output summary

# JSON Schema draft-07
python infer_schema.py data.json --output json-schema

# SQL CREATE TABLE
python infer_schema.py data.csv --output sql --table my_table
```

### Large files
```bash
# Stream a big CSV without loading into memory
python transform.py big.csv --to ndjson --stream

# Custom null values for messy data
python transform.py export.csv --to sql --null-values "N/A,#N/A,unknown,-,–"
```

---

## What Claude handles automatically

When this skill is active, Claude:

- **Auto-detects** input format from file extension (`.csv`, `.json`, `.ndjson`, `.yaml`, `.toml`, `.md`, `.tsv`)
- **Infers types** — integers, floats, booleans, dates, and nulls from string values
- **Handles encoding** — auto-detects UTF-8, UTF-8 BOM, and Latin-1; accepts `--encoding` override
- **Normalises nulls** — empty cells, `NULL`, `N/A`, `n/a`, `none`, `nil`, `NaN`, `-`
- **Picks the right SQL dialect** — SQLite, MySQL, or PostgreSQL type mappings
- **Escapes SQL values** safely — no SQL injection through `'` escaping
- **Streams large files** — CSV and NDJSON output without loading the full dataset

---

## Requirements

- **Python 3.8+** (no install needed — included in macOS, most Linux, and Windows 10+)
- **PyYAML** *(optional)* — `pip install pyyaml` for YAML input or high-fidelity YAML output
- **tomli** *(optional)* — `pip install tomli` for TOML input on Python 3.8–3.10; newer versions have the parser built in

---

## transform.py — Full Options

```
usage: transform.py [-h] --to FORMAT [--from FORMAT] [--table NAME]
                    [--dialect sqlite|mysql|postgres] [--batch N]
                    [--delimiter CHAR] [--out-delimiter CHAR] [--no-header]
                    [--md-table N] [--null-values LIST] [--flatten] [--sep SEP]
                    [--explode FIELD] [--where COND] [--sort COLS]
                    [--select COLS] [--rename OLD=NEW]
                    [--join FILE] [--on COLS] [--how inner|left]
                    [--split COL] [--overwrite] [--max-files N]
                    [--no-infer] [--stream] [--pretty]
                    [--encoding ENC] [-o FILE]
                    [input]

Key flags:
  --to           Output format: json ndjson csv tsv sql yaml markdown toml
  --table        SQL table name (default: data)
  --dialect      SQL dialect: sqlite mysql postgres (default: sqlite)
  --flatten      Recursively flatten nested JSON objects
  --sep          Separator for flattened key paths (default: __)
  --explode      Expand array field (nested paths like user__tags work): one output row per element
  --md-table     Markdown input: read the Nth table (default: the first)
  --where        Keep rows that match: COLUMN and one of = != < <= > >= ~ (contains) and a value; repeatable
  --sort         Sort by columns: total:desc,name (empty values last; not with --stream)
  --select       Write only these columns, in this order
  --rename       Rename columns: old=new,old2=new2
  --join         Add the columns of a second file where the key is the same
  --on           Key for --join: id, or customer_id=id; several with commas
  --how          inner: rows with a partner (default); left: every row of the input
  --split        Write one file per value of this column into the folder given with -o
  --overwrite    With --split: replace files that are already in the folder
  --max-files    With --split: stop if there would be more files than this (default: 1000)
  --null-values  Extra null strings, comma-separated
  --no-infer     Keep all values as strings
  --stream       Write rows as they are read (CSV/TSV/NDJSON output; JSON/YAML/TOML/Markdown input is still read whole)
  --pretty       Pretty-print JSON output
  -o FILE        Write to file instead of stdout (with --split: the folder)
```

## infer_schema.py — Full Options

```
usage: infer_schema.py [-h] [--output json-schema|sql|summary]
                       [--table NAME] [--sample N] [--enum-threshold N]
                       [--md-table N]
                       input

Key flags:
  --output          json-schema (default), sql, or summary
  --table           Table name for SQL output
  --sample          Max rows to analyze (default: 1000)
  --enum-threshold  Max unique values to list as enum (default: 20)
  --md-table        Markdown input: read the Nth table (default: the first)
```

---

## License

MIT — free to use, modify, and redistribute.

---

*Built as a Claude Code skill by [@bernhardbrugger](https://github.com/bernhardbrugger)*

## Development
```bash
pip install pytest pyyaml tomli
pytest
```
The tests cover type inference, explode/flatten, every writer (TOML output is parsed back with `tomllib` on Python 3.11+) and streaming. CI runs the tests on Linux and Windows (`.github/workflows/ci.yml`).
