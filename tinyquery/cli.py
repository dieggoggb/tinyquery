"""Command line interface: ``tinyquery "SELECT ... FROM file.csv"``."""

import argparse
import sys
import time

from . import __version__
from .engine import run
from .errors import TinyQueryError
from .formatter import FORMATS, format_result
from .lexer import tokenize
from .nodes import dump
from .parser import parse

EXAMPLES = """\
examples:
  tinyquery "SELECT * FROM examples/employees.csv LIMIT 5"
  tinyquery "SELECT dept, AVG(salary) FROM employees.csv GROUP BY dept"
  tinyquery -f json "SELECT name FROM data.json WHERE active = true"
  cat data.csv | tinyquery "SELECT * FROM stdin LIMIT 5"

supported input: .csv, .tsv, .json (array, {"key": [...]} or JSON Lines), stdin
"""


def build_arg_parser():
    p = argparse.ArgumentParser(
        prog="tinyquery",
        description="Run SQL queries on CSV, TSV and JSON files. Zero dependencies.",
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("query", nargs="?", help="the SQL query to run")
    p.add_argument("-f", "--format", choices=FORMATS, default="table",
                   help="output format (default: table)")
    p.add_argument("--tokens", action="store_true",
                   help="print the lexer's token stream and exit")
    p.add_argument("--ast", action="store_true",
                   help="print the parsed abstract syntax tree and exit")
    p.add_argument("--timing", action="store_true",
                   help="print per-stage timings to stderr")
    p.add_argument("-V", "--version", action="version", version="tinyquery " + __version__)
    return p


def _ms(seconds):
    return "%.2f ms" % (seconds * 1000.0)


def main(argv=None, stdin=None, stdout=None, stderr=None):
    """Entry point. Returns a process exit code (0 ok, 1 query error, 2 usage)."""
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if not args.query or not args.query.strip():
        parser.print_usage(stderr)
        stderr.write("tinyquery: error: a query is required (see --help)\n")
        return 2

    sql = args.query
    try:
        t0 = time.perf_counter()
        if args.tokens:
            for tok in tokenize(sql):
                stdout.write("%4d:%-4d %-8s %s\n" % (tok.line, tok.col, tok.type, tok.text))
            return 0
        query = parse(sql)
        t1 = time.perf_counter()
        if args.ast:
            stdout.write(dump(query) + "\n")
            return 0
        result = run(query, stdin=stdin)
        t2 = time.perf_counter()
        text = format_result(result, args.format)
        t3 = time.perf_counter()
    except TinyQueryError as exc:
        if exc.source is None:
            exc.source = sql
        stderr.write(exc.render() + "\n")
        return 1

    stdout.write(text)
    stdout.flush()
    if args.timing:
        stderr.write("parse %s | execute %s | format %s | total %s | %d row%s\n" % (
            _ms(t1 - t0), _ms(t2 - t1), _ms(t3 - t2), _ms(t3 - t0),
            len(result), "" if len(result) == 1 else "s"))
    return 0


def console_main():
    """Wrapper used by the script entry points: handles pipes and Ctrl-C."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        code = main()
    except KeyboardInterrupt:
        code = 130
    except BrokenPipeError:  # e.g. `tinyquery ... | head -n 3`
        try:
            sys.stdout = None
        finally:
            code = 0
    return code
