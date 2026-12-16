"""Data sources: load CSV, TSV and JSON into typed in-memory tables.

Type inference works per column. A column is:

* ``int``    if every non-null value looks like an integer,
* ``float``  if every non-null value is numeric and at least one has a fraction,
* ``bool``   if every non-null value is ``true`` / ``false`` (any case),
* ``str``    otherwise.

Empty cells and the literal ``null`` / ``NULL`` / ``Null`` become NULL.
Numbers with leading zeros (``007``, ``02134``) keep their column as text so
that zip codes and IDs are not mangled. JSON values keep their JSON types.
"""

import csv
import difflib
import io
import json
import os
import re
import sys

from .errors import DataError

NULL_TOKENS = frozenset(["", "null", "NULL", "Null"])
_INT_RE = re.compile(r"[+-]?\d+\Z")
_FLOAT_RE = re.compile(r"[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?\Z")
_LEADING_ZERO_RE = re.compile(r"[+-]?0\d")

EXTENSION_FORMATS = {
    ".csv": "csv",
    ".tsv": "tsv",
    ".tab": "tsv",
    ".json": "json",
    ".jsonl": "json",
    ".ndjson": "json",
}
STDIN_NAMES = ("stdin", "-")


class Table(object):
    """A loaded table: column names plus a list of row tuples."""

    __slots__ = ("name", "columns", "rows")

    def __init__(self, name, columns, rows):
        self.name = name
        self.columns = columns
        self.rows = rows

    def __repr__(self):
        return "Table(%r, columns=%r, rows=%d)" % (self.name, self.columns, len(self.rows))


# -- type inference ----------------------------------------------------------------


def classify(text):
    """Return the narrowest type name for one raw cell, or None for NULL."""
    s = text.strip()
    if s in NULL_TOKENS:
        return None
    if _LEADING_ZERO_RE.match(s):
        return "str"
    if _INT_RE.match(s):
        return "int"
    if _FLOAT_RE.match(s):
        return "float"
    if s.lower() in ("true", "false"):
        return "bool"
    return "str"


def infer_column(values):
    """Infer one type for a column of raw strings and convert every cell."""
    kind = None
    for raw in values:
        if raw is None:
            continue
        t = classify(raw)
        if t is None or t == kind:
            continue
        if kind is None:
            kind = t
        elif {kind, t} == {"int", "float"}:
            kind = "float"
        else:
            kind = "str"
            break

    def is_null(v):
        return v is None or v.strip() in NULL_TOKENS

    if kind == "int":
        return [None if is_null(v) else int(v) for v in values]
    if kind == "float":
        return [None if is_null(v) else float(v) for v in values]
    if kind == "bool":
        return [None if is_null(v) else v.strip().lower() == "true" for v in values]
    return [None if is_null(v) else v for v in values]


# -- parsing -------------------------------------------------------------------------


def decode(data):
    """Decode bytes as UTF-8 (BOM tolerated), falling back to Latin-1."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def sniff_format(text):
    stripped = text.lstrip()
    if stripped[:1] in ("[", "{"):
        return "json"
    first = stripped.split("\n", 1)[0]
    return "tsv" if first.count("\t") > first.count(",") else "csv"


def clean_header(header):
    names, seen = [], {}
    for i, raw in enumerate(header):
        name = (raw or "").strip() or "column_%d" % (i + 1)
        base, n = name, 1
        while name in seen:
            n += 1
            name = "%s_%d" % (base, n)
        seen[name] = True
        names.append(name)
    return names


def parse_delimited(text, delimiter, name, pos=None):
    reader = csv.reader(io.StringIO(text), delimiter=delimiter,
                        skipinitialspace=(delimiter == ","))
    try:
        try:
            header = next(reader)
        except StopIteration:
            raise DataError("'%s' is empty" % name, pos, len(name))
        columns = clean_header(header)
        width = len(columns)
        rows = []
        for record in reader:
            if not record:
                continue  # blank line
            n = len(record)
            if n < width:
                record = record + [""] * (width - n)
            elif n > width:
                extra = record[width:]
                if any(v.strip() for v in extra):
                    raise DataError(
                        "%s, line %d: expected %d fields but found %d"
                        % (name, reader.line_num, width, n), pos, len(name),
                        hint="check for an unquoted delimiter inside a value")
                record = record[:width]
            rows.append(record)
    except csv.Error as exc:
        raise DataError("%s, line %d: %s" % (name, reader.line_num, exc), pos, len(name))

    if not rows:
        return Table(name, columns, [])
    typed = [infer_column(col) for col in zip(*rows)]
    return Table(name, columns, list(zip(*typed)))


def _json_value(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    return v


def parse_json(text, name, pos=None):
    body = text.strip()
    if not body:
        raise DataError("'%s' is empty" % name, pos, len(name))
    try:
        data = json.loads(body)
    except ValueError as exc:
        # Maybe JSON Lines: one object per line.
        try:
            data = [json.loads(line) for line in body.splitlines() if line.strip()]
        except ValueError:
            raise DataError("%s: invalid JSON at line %d, column %d: %s"
                            % (name, exc.lineno, exc.colno, exc.msg), pos, len(name))

    if isinstance(data, dict):
        lists = [v for v in data.values() if isinstance(v, list)]
        # {"employees": [...]} -> rows of the single list; otherwise one row.
        data = lists[0] if len(data) == 1 and lists else [data]
    elif not isinstance(data, list):
        data = [data]

    columns, seen, records = [], set(), []
    for item in data:
        if not isinstance(item, dict):
            item = {"value": item}
        for key in item:
            if key not in seen:
                seen.add(key)
                columns.append(key)
        records.append(item)
    rows = [tuple(_json_value(rec.get(c)) for c in columns) for rec in records]
    return Table(name, columns, rows)


def parse_text(text, fmt, name, pos=None):
    fmt = fmt or sniff_format(text)
    if fmt == "json":
        return parse_json(text, name, pos)
    return parse_delimited(text, "\t" if fmt == "tsv" else ",", name, pos)


# -- loading -------------------------------------------------------------------------


def resolve_path(name, base_dir=None):
    """Find the file for a table name; ``employees`` finds ``employees.csv``."""
    base = base_dir or os.getcwd()
    candidates = [name]
    if not os.path.splitext(name)[1]:
        candidates += [name + ext for ext in (".csv", ".tsv", ".json")]
    for cand in candidates:
        path = os.path.expanduser(cand)
        if not os.path.isabs(path):
            path = os.path.join(base, path)
        if os.path.isfile(path):
            return path
    return None


def _missing_file_hint(name, base_dir):
    directory = os.path.join(base_dir or os.getcwd(), os.path.dirname(name))
    try:
        files = [f for f in os.listdir(directory)
                 if os.path.splitext(f)[1].lower() in EXTENSION_FORMATS]
    except OSError:
        return None
    match = difflib.get_close_matches(os.path.basename(name), files, n=1, cutoff=0.5)
    if match:
        return "did you mean '%s'?" % os.path.join(os.path.dirname(name), match[0])
    return None


def read_stdin():
    stream = sys.stdin
    if stream is None or (hasattr(stream, "isatty") and stream.isatty()):
        return None
    buffer = getattr(stream, "buffer", None)
    return decode(buffer.read()) if buffer is not None else stream.read()


def load_table(name, stdin=None, base_dir=None, pos=None):
    """Load the table named in FROM.

    ``stdin`` may be a string with the piped data (handy for tests); when it
    is None and the query reads FROM stdin, the real standard input is used.
    """
    if name.lower() in STDIN_NAMES:
        text = stdin if stdin is not None else read_stdin()
        if text is None:
            raise DataError("no data on stdin", pos, len(name),
                            hint='pipe data in: cat data.csv | tinyquery "SELECT * FROM stdin"')
        return parse_text(text, None, "stdin", pos)

    path = resolve_path(name, base_dir)
    if path is None:
        raise DataError("file not found: '%s'" % name, pos, len(name),
                        hint=_missing_file_hint(name, base_dir))
    try:
        with open(path, "rb") as fh:
            text = decode(fh.read())
    except OSError as exc:
        raise DataError("cannot read '%s': %s" % (name, exc.strerror or exc), pos, len(name))
    fmt = EXTENSION_FORMATS.get(os.path.splitext(path)[1].lower())
    return parse_text(text, fmt, os.path.basename(path), pos)
