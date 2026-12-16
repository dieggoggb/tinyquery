"""Output formatters: ASCII table, CSV and JSON."""

import csv
import io
import json

FORMATS = ("table", "csv", "json")


def _display_float(v):
    text = repr(v)
    if "e" in text or "n" in text or len(text) <= 12:  # sci notation, inf, nan, short
        return text
    text = ("%.4f" % v).rstrip("0")
    return text + "0" if text.endswith(".") else text


def display(v):
    """Render one value for the table view."""
    if v is None:
        return "NULL"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, float):
        return _display_float(v)
    if isinstance(v, int):
        return str(v)
    return v.replace("\r", "\\r").replace("\n", "\\n").replace("\t", " ")


def _is_numeric_column(rows, i):
    seen = False
    for row in rows:
        v = row[i]
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return False
        seen = True
    return seen


def render_table(columns, rows):
    """Render rows as a boxed ASCII table with a row-count footer."""
    count = "(%d row%s)" % (len(rows), "" if len(rows) == 1 else "s")
    if not columns:
        return count + "\n"
    cells = [[display(v) for v in row] for row in rows]
    widths = [len(c) for c in columns]
    for row in cells:
        for i, text in enumerate(row):
            if len(text) > widths[i]:
                widths[i] = len(text)
    right = [_is_numeric_column(rows, i) for i in range(len(columns))]

    border = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    def line(values, align):
        parts = []
        for text, w, r in zip(values, widths, align):
            parts.append(" " + (text.rjust(w) if r else text.ljust(w)) + " ")
        return "|" + "|".join(parts) + "|"

    out = [border, line(columns, [False] * len(columns)), border]
    out.extend(line(row, right) for row in cells)
    if cells:
        out.append(border)
    out.append(count)
    return "\n".join(out) + "\n"


def _csv_value(v):
    if v is None:
        return ""
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, float):
        return repr(v)
    return v


def render_csv(columns, rows):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_csv_value(v) for v in row])
    return buf.getvalue()


def _unique_keys(columns):
    keys, seen = [], {}
    for c in columns:
        key, n = c, 1
        while key in seen:
            n += 1
            key = "%s_%d" % (c, n)
        seen[key] = True
        keys.append(key)
    return keys


def render_json(columns, rows):
    keys = _unique_keys(columns)
    records = [dict(zip(keys, row)) for row in rows]
    return json.dumps(records, indent=2, ensure_ascii=False) + "\n"


def format_result(result, fmt="table"):
    if fmt == "table":
        return render_table(result.columns, result.rows)
    if fmt == "csv":
        return render_csv(result.columns, result.rows)
    if fmt == "json":
        return render_json(result.columns, result.rows)
    raise ValueError("unknown format %r (expected one of %s)" % (fmt, ", ".join(FORMATS)))
