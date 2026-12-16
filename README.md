# tinyquery

**A tiny SQL engine for CSV, TSV and JSON files, written from scratch in pure Python.**

No `sqlite3`. No `pandas`. No dependencies. The lexer, recursive-descent parser,
AST, query planner/executor and ASCII table formatter are all hand-written,
about 2,300 lines of readable, commented standard-library Python (3.8+).

```console
$ tinyquery "SELECT dept, COUNT(*) AS people, AVG(salary) AS avg_salary, MAX(salary) AS top
             FROM examples/employees.csv GROUP BY dept ORDER BY avg_salary DESC"
+-------------+--------+------------+--------+
| dept        | people | avg_salary | top    |
+-------------+--------+------------+--------+
| Engineering |      5 |   117000.0 | 142000 |
| Design      |      2 |    90500.0 |  93000 |
| Marketing   |      3 |    73000.0 |  78000 |
| Sales       |      4 |    69250.0 |  82000 |
| HR          |      2 |    64500.0 |  67000 |
+-------------+--------+------------+--------+
(5 rows)
```

---

## Install

One command, no `pip` required.

**Linux / macOS**

```sh
curl -fsSL https://raw.githubusercontent.com/dieggoggb/tinyquery/main/install.sh | sh
```

**Windows (PowerShell)**

```powershell
irm https://raw.githubusercontent.com/dieggoggb/tinyquery/main/setup.ps1 | iex
```

Both scripts check for Python 3.8+, copy tinyquery to a per-user folder and put a
`tinyquery` command on your `PATH`. Nothing is installed system-wide.

**Or run it straight from a clone:**

```sh
git clone https://github.com/dieggoggb/tinyquery && cd tinyquery
python tinyquery.py "SELECT * FROM examples/employees.csv LIMIT 5"
```

`pip install .` works too and installs a `tinyquery` console script.

---

## Usage

```
tinyquery [-f table|csv|json] [--tokens] [--ast] [--timing] "SQL"
```

```sh
# Query a file: the name after FROM is the path, with no quoting needed
tinyquery "SELECT name, salary FROM examples/employees.csv WHERE salary > 100000 ORDER BY salary DESC"

# The extension is optional: employees finds employees.csv / .tsv / .json
tinyquery "SELECT COUNT(*) FROM examples/employees"

# Paths with spaces: quote them
tinyquery "SELECT * FROM 'data/q3 sales.csv' LIMIT 10"

# Pipe data in through stdin (format is sniffed: CSV, TSV or JSON)
cat data.csv | tinyquery "SELECT * FROM stdin LIMIT 5"
curl -s https://api.example.com/users | tinyquery "SELECT name, email FROM stdin WHERE active"

# Machine-readable output
tinyquery -f json "SELECT dept, SUM(bonus) AS bonus FROM examples/employees.csv GROUP BY dept"
tinyquery -f csv  "SELECT * FROM examples/products.json WHERE price < 100" > cheap.csv

# Look inside the compiler
tinyquery --tokens "SELECT ..."   # token stream from the lexer
tinyquery --ast    "SELECT ..."   # abstract syntax tree from the parser
tinyquery --timing "SELECT ..."   # per-stage timings on stderr
```

Exit codes: `0` success, `1` query/data error, `2` usage error.

### More examples

```sql
-- Filtering with IN, LIKE (case-insensitive), BETWEEN and NULL checks
SELECT name, city FROM examples/employees.csv
WHERE city IN ('Austin', 'Seattle') AND name LIKE '%son%';

SELECT name, age FROM examples/employees.csv WHERE age BETWEEN 30 AND 40;
SELECT name FROM examples/employees.csv WHERE bonus IS NULL;

-- Expressions, aliases and scalar functions
SELECT UPPER(name) AS who, salary + COALESCE(bonus, 0) AS total_comp
FROM examples/employees.csv ORDER BY total_comp DESC LIMIT 3;

-- GROUP BY with HAVING, ordinals and aliases
SELECT city, COUNT(*) AS n, ROUND(AVG(age), 1) AS avg_age
FROM examples/employees.csv GROUP BY 1 HAVING n >= 3 ORDER BY n DESC, city;

-- DISTINCT, OFFSET, and queries with no FROM at all
SELECT DISTINCT dept FROM examples/employees.csv ORDER BY dept;
SELECT name FROM examples/employees.csv ORDER BY id LIMIT 5 OFFSET 10;
SELECT 2 * (3 + 4) AS answer;
```

---

## Architecture

tinyquery is built like a small compiler. A query moves through four stages,
each in its own module with no hidden coupling:

```
   "SELECT dept, AVG(salary) FROM employees.csv WHERE age > 30 GROUP BY dept"
                                      │
                                      ▼
   ┌─────────────┐   tokens   ┌──────────────┐    AST    ┌──────────────────┐
   │  lexer.py   │ ─────────▶ │  parser.py   │ ────────▶ │    engine.py     │
   │  hand-rolled│            │  recursive   │           │ plan + compile   │
   │  tokenizer  │            │  descent     │           │ to closures, run │
   └─────────────┘            └──────────────┘           └──────────────────┘
                                      ▲                            │ rows
                              nodes.py (AST)    sources.py ───────▶│
                                                CSV/TSV/JSON +     ▼
                                                type inference ┌──────────────┐
                                                               │ formatter.py │
                                                               │ table/csv/json│
                                                               └──────────────┘
```

### 1. Lexer: `tinyquery/lexer.py`

A single-pass, character-at-a-time scanner. It produces `Token(type, value, line, col)`
for keywords, identifiers (`name`, `"quoted name"`, `` `backticks` ``), numbers
(`42`, `3.14`, `.5`, `1e3`), strings (`'it''s'`), operators
(`= != <> < <= > >= + - * / %`) and punctuation, and skips `--` and `/* */` comments.
The word after `FROM` is lexed as a `PATH` token, so `FROM data/sales-2024.csv`
needs no quotes.

```console
$ tinyquery --tokens "SELECT dept, AVG(salary) FROM employees.csv WHERE age > 30"
   1:1    KEYWORD  SELECT
   1:8    IDENT    dept
   1:12   COMMA    ,
   1:14   KEYWORD  AVG
   1:17   LPAREN   (
   1:18   IDENT    salary
   1:24   RPAREN   )
   1:26   KEYWORD  FROM
   1:31   PATH     employees.csv
   1:45   KEYWORD  WHERE
   1:51   IDENT    age
   1:55   OP       >
   1:57   NUMBER   30
   1:59   EOF
```

### 2. Parser: `tinyquery/parser.py` → `tinyquery/nodes.py`

A classic recursive-descent parser with one function per grammar rule and
precedence climbing by nesting (`OR` < `AND` < `NOT` < comparisons/`IN`/`LIKE`/`BETWEEN`/`IS`
< `+ -` < `* / %` < unary). The output is a tree of small dataclasses
(`Select`, `BinaryOp`, `Aggregate`, `Column`, `Literal`, …). The full grammar sits at the
top of `parser.py`.

```console
$ tinyquery --ast "SELECT dept, AVG(salary) FROM employees.csv WHERE age > 30 GROUP BY dept"
Select
  columns:
    SelectItem
      Column dept
    SelectItem
      Aggregate AVG
        Column salary
  from: employees.csv
  where:
    BinaryOp >
      Column age
      Literal 30
  group_by:
    Column dept
```

### 3. Executor: `tinyquery/engine.py`

The engine plans a fixed pipeline:

```
load → WHERE → GROUP BY / aggregates → HAVING → project → ORDER BY → DISTINCT → OFFSET/LIMIT
```

Expressions are **compiled once into Python closures** rather than re-walking the
AST for every row: `salary > 100000` becomes a two-closure chain built ahead of time.
There are two compilers. `RowCompiler` produces closures over a single row tuple,
and `GroupCompiler` produces closures over a group of rows, which is how aggregates and
the "column must appear in GROUP BY" check work. Plain column projections skip
closures entirely and use `operator.itemgetter`.

SQL semantics that matter are implemented properly:

- **Three-valued logic.** `NULL = NULL` is `NULL`, `WHERE` keeps only `TRUE` rows,
  `NULL AND FALSE` is `FALSE`.
- **Aggregates skip NULLs.** `COUNT(*)` counts rows, `COUNT(col)` counts non-NULL
  values, and `SUM`/`AVG`/`MIN`/`MAX` of nothing is `NULL`.
- **ORDER BY** accepts output aliases, ordinals (`ORDER BY 2`), any expression,
  and columns that are not selected. Mixed `ASC`/`DESC` keys use a stable multi-pass sort.
  NULLs sort last ascending and first descending (like PostgreSQL).
- **GROUP BY** accepts columns, expressions, aliases and ordinals.

### 4. Sources and type inference: `tinyquery/sources.py`

CSV and TSV go through the stdlib `csv` reader (quoted fields, embedded commas, BOMs).
JSON can be an array of objects, an object wrapping a single array (`{"rows": [...]}`),
or JSON Lines. Each CSV/TSV column gets one inferred type:

| Column values                         | Inferred type |
|---------------------------------------|---------------|
| all integers                          | `int`         |
| all numeric, some with a fraction     | `float`       |
| all `true` / `false` (any case)       | `bool`        |
| empty, `null`, `NULL`                 | `NULL`        |
| anything else, or numbers with leading zeros (`02108`) | `str` |

Leading-zero numbers stay text, so ZIP codes and IDs keep their zeros.

### 5. Formatter: `tinyquery/formatter.py`

Boxed ASCII tables with right-aligned numeric columns, CSV (RFC 4180 quoting) or
pretty-printed JSON.

---

## Error messages

Every token and AST node remembers its line and column, so errors from **any**
stage (lexing, parsing, planning or execution) point at the exact spot:

```console
$ tinyquery "SELECT name, salry FROM examples/employees.csv"
query error: unknown column 'salry'
 --> line 1, column 14
  |
1 | SELECT name, salry FROM examples/employees.csv
  |              ^^^^^
  = hint: did you mean 'salary'?

$ tinyquery "SELECT name FROM examples/employees.csv WHERE dept = 'Sales"
syntax error: unterminated string literal
 --> line 1, column 54
  |
1 | SELECT name FROM examples/employees.csv WHERE dept = 'Sales
  |                                                      ^
  = hint: close it with a matching '

$ tinyquery "SELECT name, COUNT(*) FROM examples/employees.csv GROUP BY dept"
query error: column 'name' must appear in GROUP BY or be used in an aggregate function
 --> line 1, column 8
  |
1 | SELECT name, COUNT(*) FROM examples/employees.csv GROUP BY dept
  |        ^^^^
  = hint: add it to GROUP BY, or aggregate it, e.g. MAX(name)
```

Other hints cover trailing commas, clauses in the wrong order, `"double quotes"` used
for strings, aggregates in `WHERE` (suggesting `HAVING`) and misspelled file names.

---

## Supported SQL

| Feature        | Syntax |
|----------------|--------|
| Projection     | `SELECT *`, expressions, `AS alias`, `DISTINCT` |
| Source         | `FROM file.csv` / `.tsv` / `.json` / `.jsonl`, `FROM 'quoted path'`, `FROM stdin`, or no `FROM` |
| Filtering      | `WHERE` with `AND OR NOT`, `= != <> < <= > >=`, `[NOT] IN (...)`, `[NOT] LIKE` (`%` and `_`), `[NOT] BETWEEN`, `IS [NOT] NULL` |
| Arithmetic     | `+ - * / %`, unary `-`, parentheses, `'a' + 'b'` concatenation |
| Aggregates     | `COUNT(*)`, `COUNT([DISTINCT] x)`, `SUM`, `AVG`, `MIN`, `MAX` |
| Grouping       | `GROUP BY` expressions/aliases/ordinals, `HAVING` |
| Sorting        | `ORDER BY expr [ASC\|DESC], ...` (aliases and ordinals too) |
| Paging         | `LIMIT n [OFFSET m]` |
| Functions      | `UPPER`, `LOWER`, `LENGTH`, `ABS`, `ROUND(x[, n])`, `COALESCE(...)` |
| Literals       | `42`, `3.14`, `'text'`, `TRUE`, `FALSE`, `NULL` |
| Comments       | `-- line`, `/* block */` |

Keywords and column names are case-insensitive. Division by zero yields `NULL`.

---

## Benchmarks

End-to-end times, covering file read, CSV parsing, type inference, execution and the
returned result (best of 3), on a generated **100,000-row, 4.8 MB CSV** with 7 columns.
Measured on a Windows 11 laptop with Python 3.12.10:

| Query                                                   | Time   | Rows/sec |
|---------------------------------------------------------|-------:|---------:|
| `SELECT *` (full scan)                                  | 534 ms | 187,395  |
| `WHERE salary > 150000 AND remote`                      | 581 ms | 172,155  |
| `WHERE name LIKE '%7%'` + `COUNT(*)`                    | 731 ms | 136,796  |
| `GROUP BY dept` with `COUNT`, `AVG`, `MAX`              | 765 ms | 130,679  |
| `ORDER BY salary DESC LIMIT 10`                         | 819 ms | 122,038  |

Most of the time goes to loading and type inference (about 0.5 s per 100k rows);
the query itself adds 50 to 300 ms. To reproduce on your machine:

```sh
python bench/bench.py            # 100,000 rows
python bench/bench.py 1000000    # 1,000,000 rows
```

---

## Use it as a library

```python
from tinyquery import execute, TinyQueryError

result = execute("SELECT dept, AVG(salary) AS avg FROM examples/employees.csv GROUP BY dept")
print(result.columns)      # ['dept', 'avg']
print(result.rows[0])      # ('Engineering', 117000.0)
print(result.as_dicts())   # [{'dept': 'Engineering', 'avg': 117000.0}, ...]

try:
    execute("SELECT nope FROM examples/employees.csv")
except TinyQueryError as err:
    print(err.render())    # pretty diagnostic with caret
```

`execute(sql, stdin="a,b\n1,2\n")` lets you feed in-memory data as `FROM stdin`.

---

## Project layout

```
tinyquery/
├── tinyquery.py          # entry point: python tinyquery.py "SQL"
├── tinyquery/
│   ├── lexer.py          # SQL tokenizer
│   ├── parser.py         # recursive-descent parser
│   ├── nodes.py          # AST node types, pretty-printer, SQL formatter
│   ├── engine.py         # planner, expression compiler, executor
│   ├── sources.py        # CSV / TSV / JSON loading and type inference
│   ├── formatter.py      # table / csv / json output
│   ├── errors.py         # error types with caret diagnostics
│   └── cli.py            # argument parsing
├── tests/test_tinyquery.py
├── examples/             # employees.csv, products.json, cities.tsv
├── bench/bench.py
├── install.sh            # Linux/macOS installer
└── setup.ps1             # Windows installer
```

## Tests

```sh
python -m unittest discover tests
```

137 tests cover the lexer, parser, type inference, every SQL feature,
NULL semantics, output formats, the CLI (including real stdin piping) and the exact
text of the error diagnostics.

## Roadmap

- [x] **Milestone 1:** lexer, parser, AST, executor, aggregates, GROUP BY/HAVING, ORDER BY, LIMIT, 3 output formats
- [ ] **Milestone 2:** `JOIN` across files, `CASE WHEN`, `CAST`, date functions
- [ ] **Milestone 3:** subqueries, `UNION`, streaming execution for files larger than memory

## License

[MIT](LICENSE)
