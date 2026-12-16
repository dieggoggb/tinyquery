"""Query planner and executor.

Execution pipeline for one SELECT::

    load source -> WHERE filter -> GROUP BY / aggregates -> HAVING
                -> projection -> ORDER BY -> DISTINCT -> OFFSET / LIMIT

Expressions are not interpreted node-by-node for every row. Instead each
AST expression is *compiled* once into a tree of Python closures, so the
per-row work is a few plain function calls. Two compilers exist:

* ``RowCompiler``   - closures take one row tuple (WHERE, plain SELECT).
* ``GroupCompiler`` - closures take a list of rows (aggregate queries).

NULL follows SQL three-valued logic: comparisons with NULL yield NULL,
WHERE/HAVING keep only rows whose condition is TRUE, and aggregates skip
NULLs.
"""

import difflib
import math
import operator
import re
from functools import lru_cache
from operator import itemgetter

from . import nodes as N
from .errors import QueryError, TinyQueryError
from .parser import parse
from .sources import Table, load_table


class Result(object):
    """The output of a query: column names and a list of row tuples."""

    __slots__ = ("columns", "rows")

    def __init__(self, columns, rows):
        self.columns = columns
        self.rows = rows

    def __len__(self):
        return len(self.rows)

    def __iter__(self):
        return iter(self.rows)

    def as_dicts(self):
        return [dict(zip(self.columns, row)) for row in self.rows]

    def __repr__(self):
        return "Result(columns=%r, rows=%d)" % (self.columns, len(self.rows))


# -- value semantics --------------------------------------------------------------

_NUMBER_RE = re.compile(r"\s*[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\s*\Z")
_INT_RE = re.compile(r"\s*[+-]?\d+\s*\Z")


def parse_number(text):
    """Parse a numeric string, or return None if it is not a number."""
    if _INT_RE.match(text):
        return int(text)
    if _NUMBER_RE.match(text):
        return float(text)
    return None


def to_text(v):
    if v is None:
        return None
    if v is True:
        return "true"
    if v is False:
        return "false"
    return v if isinstance(v, str) else repr(v) if isinstance(v, float) else str(v)


def type_name(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    return "text"


def truth(v):
    """SQL truthiness: NULL stays NULL, numbers are true when non-zero."""
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    n = parse_number(v)
    return bool(n) if n is not None else False


def _coerce_pair(a, b):
    """Make a text/number pair comparable (numeric text compares as a number)."""
    a_text, b_text = isinstance(a, str), isinstance(b, str)
    if a_text == b_text:
        return a, b
    if a_text:
        n = parse_number(a)
        return (n, b) if n is not None else (a, to_text(b))
    n = parse_number(b)
    return (a, n) if n is not None else (to_text(a), b)


def _make_comparison(op):
    fn = {"=": operator.eq, "!=": operator.ne, "<": operator.lt,
          "<=": operator.le, ">": operator.gt, ">=": operator.ge}[op]

    def compare(a, b):
        if a is None or b is None:
            return None
        if type(a) is type(b):
            return fn(a, b)
        return fn(*_coerce_pair(a, b))
    return compare


sql_eq = _make_comparison("=")


def sort_key(v):
    """Total order over mixed values: numbers < text, NULLs last."""
    if v is None:
        return (1, 0, 0)
    if isinstance(v, str):
        return (0, 1, v)
    return (0, 0, v)


def _to_number(v, op, node):
    if isinstance(v, (int, float)):
        return v
    n = parse_number(v)
    if n is None:
        raise QueryError("cannot apply '%s' to %s value %r" % (op, type_name(v), v),
                         node.pos, len(op))
    return n


def _make_arith(op, node):
    def arith(a, b):
        if a is None or b is None:
            return None
        if op == "+" and isinstance(a, str) and isinstance(b, str):
            return a + b
        a = _to_number(a, op, node)
        b = _to_number(b, op, node)
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if b == 0:
            return None  # division by zero yields NULL, like SQLite
        if op == "/":
            return a / b
        if isinstance(a, int) and isinstance(b, int):
            return int(math.fmod(a, b))
        return math.fmod(a, b)
    return arith


@lru_cache(maxsize=256)
def like_regex(pattern):
    """Translate a LIKE pattern (% and _) into a compiled regex."""
    out = []
    for ch in pattern:
        if ch == "%":
            out.append(".*")
        elif ch == "_":
            out.append(".")
        else:
            out.append(re.escape(ch))
    return re.compile("".join(out), re.IGNORECASE | re.DOTALL)


def _round(x, digits=0):
    """Round half away from zero (SQL style, not banker's rounding)."""
    factor = 10 ** digits
    value = math.floor(abs(x) * factor + 0.5) / factor
    value = math.copysign(value, x)
    return int(value) if digits <= 0 else value


def _num_arg(name):
    def check(v):
        if isinstance(v, (int, float)):
            return v
        n = parse_number(v)
        if n is None:
            raise ValueError("%s() expects a number, got %r" % (name, v))
        return n
    return check


# name -> (min args, max args or None, implementation, propagate NULL)
SCALAR_FUNCTIONS = {
    "UPPER": (1, 1, lambda v: to_text(v).upper(), True),
    "LOWER": (1, 1, lambda v: to_text(v).lower(), True),
    "LENGTH": (1, 1, lambda v: len(to_text(v)), True),
    "ABS": (1, 1, lambda v: abs(_num_arg("ABS")(v)), True),
    "ROUND": (1, 2, lambda v, d=0: _round(_num_arg("ROUND")(v), int(_num_arg("ROUND")(d))), True),
    "COALESCE": (1, None, lambda *vs: next((v for v in vs if v is not None), None), False),
}


# -- name resolution ---------------------------------------------------------------


class Scope(object):
    """Maps column names to tuple indexes (exact match first, then case-insensitive)."""

    def __init__(self, columns, has_source=True):
        self.columns = list(columns)
        self.has_source = has_source
        self.exact = {}
        self.folded = {}
        for i, c in enumerate(self.columns):
            self.exact.setdefault(c, i)
            self.folded.setdefault(c.lower(), []).append(i)

    def lookup(self, name):
        if name in self.exact:
            return self.exact[name]
        matches = self.folded.get(name.lower())
        if matches and len(matches) == 1:
            return matches[0]
        return None

    def unknown(self, node):
        name = node.name
        length = len(name) + (2 if node.quoted else 0)
        hint = None
        if node.quoted:
            hint = ("double quotes name a column; for text use single quotes: '%s'"
                    % name.replace("'", "''"))
        elif not self.has_source:
            hint = "this query has no FROM clause"
        else:
            close = difflib.get_close_matches(name, self.columns, n=1, cutoff=0.6)
            if not close:
                close = difflib.get_close_matches(
                    name.lower(), [c.lower() for c in self.columns], n=1, cutoff=0.6)
                close = [self.columns[self.folded[close[0]][0]]] if close else []
            if close:
                hint = "did you mean '%s'?" % close[0]
            elif self.columns:
                shown = ", ".join(self.columns[:12]) + (", ..." if len(self.columns) > 12 else "")
                hint = "available columns: %s" % shown
        raise QueryError("unknown column '%s'" % name, node.pos, length, hint)


# -- expression compilers ------------------------------------------------------------


class RowCompiler(object):
    """Compile expressions into closures that take a single row tuple."""

    def __init__(self, scope, clause, aliases=None):
        self.scope = scope
        self.clause = clause
        self.aliases = aliases or {}
        self._expanding = set()

    def compile(self, node):
        method = getattr(self, "c_" + type(node).__name__)
        return method(node)

    # leaves

    def c_Literal(self, node):
        value = node.value
        return lambda _: value

    def c_Column(self, node):
        idx = self.scope.lookup(node.name)
        if idx is None:
            key = node.name.lower()
            alias = self.aliases.get(key)
            if alias is not None and key not in self._expanding:
                self._expanding.add(key)
                try:
                    return self.compile(alias)
                finally:
                    self._expanding.discard(key)
            self.scope.unknown(node)
        return self.column(idx, node)

    def column(self, idx, node):
        return itemgetter(idx)

    def c_Star(self, node):
        raise QueryError("'*' is only allowed as a select item or inside COUNT(*)", node.pos)

    def c_Aggregate(self, node):
        hint = "use HAVING to filter on aggregates" if self.clause == "WHERE" else None
        raise QueryError("aggregate function %s() is not allowed in %s" % (node.name, self.clause),
                         node.pos, len(node.name), hint)

    # operators

    def c_UnaryOp(self, node):
        f = self.compile(node.operand)
        if node.op == "NOT":
            def not_(r):
                t = truth(f(r))
                return None if t is None else not t
            return not_

        def neg(r):
            v = f(r)
            return None if v is None else -_to_number(v, "-", node)
        return neg

    def c_BinaryOp(self, node):
        lf, rf = self.compile(node.left), self.compile(node.right)
        op = node.op
        if op == "AND":
            def and_(r):
                left = truth(lf(r))
                if left is False:
                    return False
                right = truth(rf(r))
                if right is False:
                    return False
                return None if left is None or right is None else True
            return and_
        if op == "OR":
            def or_(r):
                left = truth(lf(r))
                if left is True:
                    return True
                right = truth(rf(r))
                if right is True:
                    return True
                return None if left is None or right is None else False
            return or_
        if op in ("=", "!=", "<", "<=", ">", ">="):
            cmp = _make_comparison(op)
            # Fast path: column compared with a constant.
            if isinstance(node.right, N.Literal):
                const = node.right.value
                return lambda r: cmp(lf(r), const)
            return lambda r: cmp(lf(r), rf(r))
        arith = _make_arith(op, node)
        return lambda r: arith(lf(r), rf(r))

    def c_InList(self, node):
        f = self.compile(node.expr)
        items = [self.compile(i) for i in node.items]
        negated = node.negated

        def in_(r):
            v = f(r)
            if v is None:
                return None
            saw_null = False
            for item in items:
                result = sql_eq(v, item(r))
                if result:
                    return not negated
                if result is None:
                    saw_null = True
            return None if saw_null else negated
        return in_

    def c_Like(self, node):
        f = self.compile(node.expr)
        negated = node.negated
        if isinstance(node.pattern, N.Literal) and isinstance(node.pattern.value, str):
            rx = like_regex(node.pattern.value)

            def like_const(r):
                v = f(r)
                if v is None:
                    return None
                return (rx.fullmatch(to_text(v)) is not None) != negated
            return like_const
        pf = self.compile(node.pattern)

        def like(r):
            v, p = f(r), pf(r)
            if v is None or p is None:
                return None
            return (like_regex(to_text(p)).fullmatch(to_text(v)) is not None) != negated
        return like

    def c_Between(self, node):
        f, lo, hi = self.compile(node.expr), self.compile(node.low), self.compile(node.high)
        ge, le = _make_comparison(">="), _make_comparison("<=")
        negated = node.negated

        def between(r):
            v = f(r)
            a, b = ge(v, lo(r)), le(v, hi(r))
            if a is False or b is False:
                return negated
            if a is None or b is None:
                return None
            return not negated
        return between

    def c_IsNull(self, node):
        f = self.compile(node.expr)
        if node.negated:
            return lambda r: f(r) is not None
        return lambda r: f(r) is None

    def c_FuncCall(self, node):
        spec = SCALAR_FUNCTIONS.get(node.name)
        if spec is None:
            raise QueryError("unknown function %s()" % node.name, node.pos, len(node.name),
                             hint="available: %s, COUNT, SUM, AVG, MIN, MAX"
                             % ", ".join(sorted(SCALAR_FUNCTIONS)))
        lo, hi, impl, strict = spec
        n = len(node.args)
        if n < lo or (hi is not None and n > hi):
            expected = str(lo) if lo == hi else ("%d or more" % lo if hi is None else "%d-%d" % (lo, hi))
            raise QueryError("%s() takes %s argument%s, got %d"
                             % (node.name, expected, "" if expected == "1" else "s", n),
                             node.pos, len(node.name))
        args = [self.compile(a) for a in node.args]

        def call(r):
            values = [a(r) for a in args]
            if strict and any(v is None for v in values):
                return None
            try:
                return impl(*values)
            except ValueError as exc:
                raise QueryError(str(exc), node.pos, len(node.name))
        return call


class GroupCompiler(RowCompiler):
    """Compile expressions into closures that take a group (list of rows)."""

    def __init__(self, scope, group_exprs, aliases=None):
        super(GroupCompiler, self).__init__(scope, "SELECT", aliases)
        self.group_exprs = group_exprs
        self.group_cols = set()
        for e in group_exprs:
            if isinstance(e, N.Column):
                idx = scope.lookup(e.name)
                if idx is not None:
                    self.group_cols.add(idx)
        self.row = RowCompiler(scope, "an aggregate argument")

    def compile(self, node):
        if not isinstance(node, (N.Column, N.Literal)):
            for e in self.group_exprs:
                if e == node:  # e.g. GROUP BY UPPER(dept) ... SELECT UPPER(dept)
                    f = self.row.compile(node)
                    return lambda g: f(g[0])
        return super(GroupCompiler, self).compile(node)

    def column(self, idx, node):
        if idx not in self.group_cols:
            raise QueryError(
                "column '%s' must appear in GROUP BY or be used in an aggregate function"
                % node.name, node.pos, len(node.name),
                hint="add it to GROUP BY, or aggregate it, e.g. MAX(%s)" % node.name)
        return lambda g: g[0][idx]

    def c_Aggregate(self, node):
        name = node.name
        if node.arg is None:
            return len  # COUNT(*)
        arg = self.row.compile(node.arg)
        distinct = node.distinct

        def values(group):
            vals = [v for v in map(arg, group) if v is not None]
            if distinct:
                seen, unique = set(), []
                for v in vals:
                    if v not in seen:
                        seen.add(v)
                        unique.append(v)
                vals = unique
            return vals

        def numeric(vals):
            out = []
            for v in vals:
                if isinstance(v, str):
                    n = parse_number(v)
                    if n is None:
                        raise QueryError("%s() expects numbers, found text %r" % (name, v),
                                         node.pos, len(name))
                    v = n
                out.append(v)
            return out

        def total(nums):
            if any(isinstance(v, float) for v in nums):
                return math.fsum(nums)
            return sum(nums)

        if name == "COUNT":
            return lambda g: len(values(g))
        if name == "SUM":
            def sum_(g):
                vals = values(g)
                return total(numeric(vals)) if vals else None
            return sum_
        if name == "AVG":
            def avg(g):
                vals = values(g)
                return total(numeric(vals)) / len(vals) if vals else None
            return avg
        pick = min if name == "MIN" else max

        def extreme(g):
            vals = values(g)
            return pick(vals, key=sort_key) if vals else None
        return extreme


# -- executor -----------------------------------------------------------------------------


def _default_name(expr):
    return expr.name if isinstance(expr, N.Column) else N.format_expr(expr)


def _is_int_literal(node):
    return isinstance(node, N.Literal) and isinstance(node.value, int) \
        and not isinstance(node.value, bool)


class Executor(object):
    def __init__(self, query, stdin=None, base_dir=None):
        self.query = query
        self.stdin = stdin
        self.base_dir = base_dir

    def load(self):
        src = self.query.source
        if src is None:
            return Table("(none)", [], [()])  # SELECT 1 + 1 -> a single empty row
        return load_table(src.name, stdin=self.stdin, base_dir=self.base_dir, pos=src.pos)

    def run(self):
        q = self.query
        table = self.load()
        scope = Scope(table.columns, has_source=q.source is not None)

        # 1. Expand the select list into (expression, output name) pairs.
        items, aliases = [], {}
        for item in q.columns:
            if isinstance(item, N.Star):
                if q.source is None:
                    raise QueryError("SELECT * requires a FROM clause", item.pos)
                items.extend((N.Column(c, pos=item.pos), c) for c in table.columns)
            else:
                name = item.alias if item.alias is not None else _default_name(item.expr)
                items.append((item.expr, name))
                if item.alias is not None:
                    aliases.setdefault(item.alias.lower(), item.expr)

        # 2. WHERE
        rows = table.rows
        if q.where is not None:
            pred = RowCompiler(scope, "WHERE").compile(q.where)
            rows = [r for r in rows if truth(pred(r))]

        # 3. GROUP BY / aggregates / HAVING
        group_exprs = [self.resolve_ref(e, items, aliases, scope, "GROUP BY") for e in q.group_by]
        order_exprs = [o.expr for o in q.order_by]
        aggregate = bool(group_exprs) or q.having is not None or any(
            N.contains_aggregate(e) for e in [e for e, _ in items] + order_exprs)

        if aggregate:
            for e in group_exprs:
                RowCompiler(scope, "GROUP BY").compile(e)  # validate early
            units = self.group(rows, group_exprs, scope)
            comp = GroupCompiler(scope, group_exprs, aliases)
            if q.having is not None:
                having = comp.compile(q.having)
                units = [u for u in units if truth(having(u))]
        else:
            units = rows
            comp = RowCompiler(scope, "SELECT", aliases)

        # 4. Projection
        outputs = self.project(items, units, comp, scope, aggregate)

        # 5. ORDER BY
        if q.order_by:
            outputs = self.order(q.order_by, items, units, outputs, comp)

        # 6. DISTINCT, OFFSET, LIMIT
        if q.distinct:
            seen, unique = set(), []
            for row in outputs:
                if row not in seen:
                    seen.add(row)
                    unique.append(row)
            outputs = unique
        start = q.offset or 0
        if q.limit is not None:
            outputs = outputs[start:start + q.limit]
        elif start:
            outputs = outputs[start:]

        return Result([name for _, name in items], outputs)

    def resolve_ref(self, expr, items, aliases, scope, clause):
        """GROUP BY 1 / GROUP BY alias -> the matching select expression."""
        if _is_int_literal(expr):
            n = expr.value
            if not 1 <= n <= len(items):
                raise QueryError("%s position %d is out of range (1-%d)" % (clause, n, len(items)),
                                 expr.pos, len(str(n)))
            return items[n - 1][0]
        if isinstance(expr, N.Column) and scope.lookup(expr.name) is None \
                and expr.name.lower() in aliases:
            return aliases[expr.name.lower()]
        return expr

    @staticmethod
    def group(rows, group_exprs, scope):
        if not group_exprs:
            return [rows]  # whole table is one group (even when empty)
        keys = [RowCompiler(scope, "GROUP BY").compile(e) for e in group_exprs]
        groups = {}
        if len(keys) == 1:
            key = keys[0]
            for r in rows:
                k = key(r)
                bucket = groups.get(k)
                if bucket is None:
                    groups[k] = [r]
                else:
                    bucket.append(r)
        else:
            for r in rows:
                groups.setdefault(tuple(k(r) for k in keys), []).append(r)
        return list(groups.values())

    @staticmethod
    def project(items, units, comp, scope, aggregate):
        if not aggregate and items and all(
                isinstance(e, N.Column) and scope.lookup(e.name) is not None for e, _ in items):
            idxs = [scope.lookup(e.name) for e, _ in items]
            if len(idxs) == 1:
                i = idxs[0]
                return [(r[i],) for r in units]
            if idxs == list(range(len(scope.columns))):
                return [tuple(r) for r in units]  # SELECT *
            getter = itemgetter(*idxs)
            return [getter(r) for r in units]
        fns = [comp.compile(e) for e, _ in items]
        return [tuple(f(u) for f in fns) for u in units]

    def order(self, order_by, items, units, outputs, comp):
        names = [name.lower() for _, name in items]
        keys = []
        for o in order_by:
            e = o.expr
            if _is_int_literal(e):
                if not 1 <= e.value <= len(items):
                    raise QueryError("ORDER BY position %d is out of range (1-%d)"
                                     % (e.value, len(items)), e.pos, len(str(e.value)))
                keys.append((True, e.value - 1, o.desc))
            elif isinstance(e, N.Column) and e.name.lower() in names:
                keys.append((True, names.index(e.name.lower()), o.desc))
            else:
                keys.append((False, comp.compile(e), o.desc))

        pairs = list(zip(units, outputs))
        # Stable multi-pass sort: least significant key first.
        for is_output, ref, desc in reversed(keys):
            if is_output:
                pairs.sort(key=lambda p, i=ref: sort_key(p[1][i]), reverse=desc)
            else:
                pairs.sort(key=lambda p, f=ref: sort_key(f(p[0])), reverse=desc)
        return [out for _, out in pairs]


def run(query, stdin=None, base_dir=None):
    """Execute an already parsed query AST."""
    return Executor(query, stdin=stdin, base_dir=base_dir).run()


def execute(sql, stdin=None, base_dir=None):
    """Parse and execute ``sql``; returns a Result.

    Errors raised from any stage carry the SQL text so ``err.render()``
    can draw a caret under the problem.
    """
    try:
        return run(parse(sql), stdin=stdin, base_dir=base_dir)
    except TinyQueryError as exc:
        if exc.source is None:
            exc.source = sql
        raise
