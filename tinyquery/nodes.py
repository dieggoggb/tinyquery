"""Abstract Syntax Tree node definitions.

The parser produces a single ``Select`` node. Expression nodes are plain
dataclasses; their ``pos`` field (line, column) is excluded from equality so
that two structurally identical expressions compare equal, which the engine
uses to match SELECT expressions against GROUP BY expressions.
"""

from dataclasses import dataclass, field, fields
from typing import Any, List, Optional, Tuple

Pos = Optional[Tuple[int, int]]


def _pos():
    return field(default=None, compare=False, repr=False)


class Node(object):
    """Marker base class for every AST node."""


# -- expressions ---------------------------------------------------------------


@dataclass
class Literal(Node):
    value: Any
    pos: Pos = _pos()


@dataclass
class Column(Node):
    name: str
    quoted: bool = field(default=False, compare=False, repr=False)
    pos: Pos = _pos()


@dataclass
class Star(Node):
    pos: Pos = _pos()


@dataclass
class UnaryOp(Node):
    op: str                      # '-' or 'NOT'
    operand: Node
    pos: Pos = _pos()


@dataclass
class BinaryOp(Node):
    op: str                      # + - * / % = != < <= > >= AND OR
    left: Node
    right: Node
    pos: Pos = _pos()


@dataclass
class InList(Node):
    expr: Node
    items: List[Node]
    negated: bool = False
    pos: Pos = _pos()


@dataclass
class Like(Node):
    expr: Node
    pattern: Node
    negated: bool = False
    pos: Pos = _pos()


@dataclass
class Between(Node):
    expr: Node
    low: Node
    high: Node
    negated: bool = False
    pos: Pos = _pos()


@dataclass
class IsNull(Node):
    expr: Node
    negated: bool = False
    pos: Pos = _pos()


@dataclass
class Aggregate(Node):
    name: str                    # COUNT SUM AVG MIN MAX
    arg: Optional[Node]          # None means COUNT(*)
    distinct: bool = False
    pos: Pos = _pos()


@dataclass
class FuncCall(Node):
    name: str                    # upper-cased scalar function name
    args: List[Node] = field(default_factory=list)
    pos: Pos = _pos()


# -- statement -------------------------------------------------------------------


@dataclass
class SelectItem(Node):
    expr: Node
    alias: Optional[str] = None
    pos: Pos = _pos()


@dataclass
class OrderItem(Node):
    expr: Node
    desc: bool = False
    pos: Pos = _pos()


@dataclass
class Source(Node):
    name: str
    pos: Pos = _pos()


@dataclass
class Select(Node):
    columns: List[Node]
    source: Optional[Source] = None
    where: Optional[Node] = None
    group_by: List[Node] = field(default_factory=list)
    having: Optional[Node] = None
    order_by: List[OrderItem] = field(default_factory=list)
    limit: Optional[int] = None
    offset: Optional[int] = None
    distinct: bool = False
    pos: Pos = _pos()


# -- helpers ---------------------------------------------------------------------


def walk(node):
    """Yield ``node`` and every node below it (pre-order)."""
    yield node
    for f in fields(node):
        value = getattr(node, f.name)
        if isinstance(value, Node):
            for sub in walk(value):
                yield sub
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, Node):
                    for sub in walk(item):
                        yield sub


def contains_aggregate(node):
    return node is not None and any(isinstance(n, Aggregate) for n in walk(node))


_PRECEDENCE = {
    "OR": 1, "AND": 2,
    "=": 4, "!=": 4, "<": 4, "<=": 4, ">": 4, ">=": 4,
    "+": 5, "-": 5, "*": 6, "/": 6, "%": 6,
}


def _prec(node):
    if isinstance(node, BinaryOp):
        return _PRECEDENCE[node.op]
    if isinstance(node, UnaryOp) and node.op == "NOT":
        return 3
    if isinstance(node, (InList, Like, Between, IsNull)):
        return 4
    return 10


def _ident(name):
    from .lexer import KEYWORDS
    simple = name and (name[0].isalpha() or name[0] == "_") and \
        all(c.isalnum() or c == "_" for c in name)
    if simple and name.upper() not in KEYWORDS:
        return name
    return '"%s"' % name.replace('"', '""')


def format_expr(node):
    """Render an expression back to SQL text (used for column headers)."""
    if isinstance(node, Literal):
        v = node.value
        if v is None:
            return "NULL"
        if v is True:
            return "TRUE"
        if v is False:
            return "FALSE"
        if isinstance(v, str):
            return "'%s'" % v.replace("'", "''")
        return repr(v)
    if isinstance(node, Column):
        return _ident(node.name)
    if isinstance(node, Star):
        return "*"
    if isinstance(node, Aggregate):
        if node.arg is None:
            return "%s(*)" % node.name
        return "%s(%s%s)" % (node.name, "DISTINCT " if node.distinct else "", format_expr(node.arg))
    if isinstance(node, FuncCall):
        return "%s(%s)" % (node.name, ", ".join(format_expr(a) for a in node.args))
    if isinstance(node, UnaryOp):
        inner = _wrap(node.operand, _prec(node), False)
        return ("NOT " + inner) if node.op == "NOT" else ("-" + inner)
    if isinstance(node, BinaryOp):
        p = _prec(node)
        return "%s %s %s" % (_wrap(node.left, p, False), node.op, _wrap(node.right, p, True))
    neg = "NOT " if getattr(node, "negated", False) else ""
    if isinstance(node, InList):
        return "%s %sIN (%s)" % (_wrap(node.expr, 4, False), neg,
                                 ", ".join(format_expr(i) for i in node.items))
    if isinstance(node, Like):
        return "%s %sLIKE %s" % (_wrap(node.expr, 4, False), neg, _wrap(node.pattern, 4, True))
    if isinstance(node, Between):
        return "%s %sBETWEEN %s AND %s" % (_wrap(node.expr, 4, False), neg,
                                           _wrap(node.low, 4, True), _wrap(node.high, 4, True))
    if isinstance(node, IsNull):
        return "%s IS %sNULL" % (_wrap(node.expr, 4, False), neg)
    raise TypeError("cannot format %r" % (node,))


def _wrap(child, parent_prec, right):
    text = format_expr(child)
    cp = _prec(child)
    if cp < parent_prec or (right and cp == parent_prec and cp < 10):
        return "(%s)" % text
    return text


def dump(node):
    """Pretty-print an AST as an indented tree (used by ``--ast``)."""
    lines = []

    def emit(depth, text):
        lines.append("  " * depth + text)

    def visit(n, depth):
        if isinstance(n, Select):
            emit(depth, "Select" + (" DISTINCT" if n.distinct else ""))
            emit(depth + 1, "columns:")
            for c in n.columns:
                visit(c, depth + 2)
            if n.source is not None:
                emit(depth + 1, "from: %s" % n.source.name)
            if n.where is not None:
                emit(depth + 1, "where:")
                visit(n.where, depth + 2)
            if n.group_by:
                emit(depth + 1, "group_by:")
                for g in n.group_by:
                    visit(g, depth + 2)
            if n.having is not None:
                emit(depth + 1, "having:")
                visit(n.having, depth + 2)
            if n.order_by:
                emit(depth + 1, "order_by:")
                for o in n.order_by:
                    visit(o, depth + 2)
            if n.limit is not None:
                emit(depth + 1, "limit: %d" % n.limit)
            if n.offset is not None:
                emit(depth + 1, "offset: %d" % n.offset)
        elif isinstance(n, SelectItem):
            emit(depth, "SelectItem" + (" AS %s" % n.alias if n.alias else ""))
            visit(n.expr, depth + 1)
        elif isinstance(n, OrderItem):
            emit(depth, "OrderItem %s" % ("DESC" if n.desc else "ASC"))
            visit(n.expr, depth + 1)
        elif isinstance(n, Literal):
            emit(depth, "Literal %s" % format_expr(n))
        elif isinstance(n, Column):
            emit(depth, "Column %s" % n.name)
        elif isinstance(n, Star):
            emit(depth, "Star")
        elif isinstance(n, UnaryOp):
            emit(depth, "UnaryOp %s" % n.op)
            visit(n.operand, depth + 1)
        elif isinstance(n, BinaryOp):
            emit(depth, "BinaryOp %s" % n.op)
            visit(n.left, depth + 1)
            visit(n.right, depth + 1)
        elif isinstance(n, Aggregate):
            emit(depth, "Aggregate %s%s" % (n.name, " DISTINCT" if n.distinct else ""))
            if n.arg is None:
                emit(depth + 1, "Star")
            else:
                visit(n.arg, depth + 1)
        elif isinstance(n, FuncCall):
            emit(depth, "Call %s" % n.name)
            for a in n.args:
                visit(a, depth + 1)
        elif isinstance(n, InList):
            emit(depth, "NotIn" if n.negated else "In")
            visit(n.expr, depth + 1)
            for i in n.items:
                visit(i, depth + 2)
        elif isinstance(n, Like):
            emit(depth, "NotLike" if n.negated else "Like")
            visit(n.expr, depth + 1)
            visit(n.pattern, depth + 1)
        elif isinstance(n, Between):
            emit(depth, "NotBetween" if n.negated else "Between")
            visit(n.expr, depth + 1)
            visit(n.low, depth + 1)
            visit(n.high, depth + 1)
        elif isinstance(n, IsNull):
            emit(depth, "IsNotNull" if n.negated else "IsNull")
            visit(n.expr, depth + 1)
        else:  # pragma: no cover
            emit(depth, repr(n))

    visit(node, 0)
    return "\n".join(lines)
