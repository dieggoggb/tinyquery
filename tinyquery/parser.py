"""Recursive-descent SQL parser.

Grammar (lowest to highest precedence for expressions)::

    query      := SELECT [DISTINCT] items [FROM source]
                  [WHERE expr] [GROUP BY exprs] [HAVING expr]
                  [ORDER BY order (',' order)*] [LIMIT int [OFFSET int]] [';']
    items      := item (',' item)*
    item       := '*' | expr [[AS] name]
    order      := expr [ASC | DESC]

    expr       := or
    or         := and (OR and)*
    and        := not (AND not)*
    not        := NOT not | predicate
    predicate  := additive [ cmp_op additive
                           | [NOT] IN '(' exprs ')'
                           | [NOT] LIKE additive
                           | [NOT] BETWEEN additive AND additive
                           | IS [NOT] NULL ]
    additive   := term (('+' | '-') term)*
    term       := unary (('*' | '/' | '%') unary)*
    unary      := ('-' | '+') unary | primary
    primary    := NUMBER | STRING | TRUE | FALSE | NULL | '(' expr ')'
                | AGG '(' [DISTINCT] (expr | '*') ')'
                | IDENT '(' [exprs] ')'
                | IDENT
"""

from . import nodes as N
from .errors import ParseError
from .lexer import AGGREGATES, T, tokenize

COMPARISON_OPS = ("=", "!=", "<", "<=", ">", ">=")
CLAUSE_KEYWORDS = ("SELECT", "FROM", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "OFFSET")
CLAUSE_ORDER_HINT = ("clauses must appear in this order: SELECT, FROM, WHERE, "
                     "GROUP BY, HAVING, ORDER BY, LIMIT")


class Parser(object):
    def __init__(self, tokens, source=""):
        self.tokens = tokens
        self.source = source
        self.i = 0

    # -- token helpers ---------------------------------------------------------

    @property
    def cur(self):
        return self.tokens[self.i]

    def peek(self, k=1):
        j = min(self.i + k, len(self.tokens) - 1)
        return self.tokens[j]

    @property
    def prev(self):
        return self.tokens[self.i - 1] if self.i > 0 else None

    def advance(self):
        tok = self.tokens[self.i]
        if tok.type != T.EOF:
            self.i += 1
        return tok

    def is_kw(self, *words):
        return self.cur.type == T.KEYWORD and self.cur.value in words

    def is_op(self, *ops):
        return self.cur.type == T.OP and self.cur.value in ops

    def accept_kw(self, word):
        if self.is_kw(word):
            return self.advance()
        return None

    def expect_kw(self, word, after=None):
        if self.is_kw(word):
            return self.advance()
        where = " after %s" % after if after else ""
        self.error("expected %s%s, found %s" % (word, where, self.cur.describe()))

    def expect(self, type, what, hint=None):
        if self.cur.type == type:
            return self.advance()
        self.error("expected %s, found %s" % (what, self.cur.describe()), hint=hint)

    def error(self, message, tok=None, hint=None):
        tok = tok or self.cur
        raise ParseError(message, tok.pos, len(tok.text) or 1, hint, self.source)

    # -- statement -------------------------------------------------------------

    def parse_query(self):
        if not self.is_kw("SELECT"):
            if self.cur.type == T.EOF:
                self.error("empty query", hint='try: SELECT * FROM data.csv')
            self.error("expected SELECT at the start of the query, found %s" % self.cur.describe(),
                       hint="tinyquery only supports SELECT statements")
        start = self.advance()
        query = N.Select(columns=[], pos=start.pos)
        query.distinct = bool(self.accept_kw("DISTINCT"))
        query.columns = self.parse_select_list()

        if self.accept_kw("FROM"):
            tok = self.cur
            if tok.type != T.PATH:
                self.error("expected a file name after FROM, found %s" % tok.describe(),
                           hint="e.g. FROM employees.csv, FROM 'my data.json' or FROM stdin")
            self.advance()
            query.source = N.Source(tok.value, pos=tok.pos)

        if self.accept_kw("WHERE"):
            query.where = self.parse_expr()
        if self.accept_kw("GROUP"):
            self.expect_kw("BY", after="GROUP")
            query.group_by = self.parse_expr_list()
        if self.accept_kw("HAVING"):
            query.having = self.parse_expr()
        if self.accept_kw("ORDER"):
            self.expect_kw("BY", after="ORDER")
            query.order_by = [self.parse_order_item()]
            while self.cur.type == T.COMMA:
                self.advance()
                query.order_by.append(self.parse_order_item())
        if self.accept_kw("LIMIT"):
            query.limit = self.parse_count("LIMIT")
            if self.accept_kw("OFFSET"):
                query.offset = self.parse_count("OFFSET")

        if self.cur.type == T.SEMI:
            self.advance()
        if self.cur.type != T.EOF:
            hint = None
            if self.cur.type == T.KEYWORD and self.cur.value in CLAUSE_KEYWORDS:
                hint = CLAUSE_ORDER_HINT
            elif self.cur.type == T.SEMI:
                hint = "only one statement is allowed per query"
            elif self.prev is not None and self.prev.type in (T.IDENT, T.NUMBER, T.STRING, T.RPAREN):
                hint = "missing a comma or an operator?"
            self.error("unexpected %s" % self.cur.describe(), hint=hint)
        return query

    def parse_select_list(self):
        items = [self.parse_select_item()]
        while self.cur.type == T.COMMA:
            self.advance()
            items.append(self.parse_select_item())
        return items

    def parse_select_item(self):
        tok = self.cur
        if self.is_op("*"):
            self.advance()
            return N.Star(pos=tok.pos)
        expr = self.parse_expr()
        alias = None
        if self.accept_kw("AS"):
            name_tok = self.cur
            if name_tok.type == T.KEYWORD:  # `AS count`, `AS avg` read naturally
                alias = self.advance().text
            elif name_tok.type in (T.IDENT, T.STRING):
                alias = self.advance().value
            else:
                self.error("expected an alias name after AS, found %s" % name_tok.describe())
        elif self.cur.type == T.IDENT:
            alias = self.advance().value
        return N.SelectItem(expr, alias, pos=tok.pos)

    def parse_order_item(self):
        tok = self.cur
        expr = self.parse_expr()
        desc = False
        if self.accept_kw("DESC"):
            desc = True
        else:
            self.accept_kw("ASC")
        return N.OrderItem(expr, desc, pos=tok.pos)

    def parse_count(self, clause):
        tok = self.cur
        if tok.type == T.NUMBER and isinstance(tok.value, int):
            self.advance()
            return tok.value
        self.error("%s expects a non-negative integer, found %s" % (clause, tok.describe()))

    def parse_expr_list(self):
        exprs = [self.parse_expr()]
        while self.cur.type == T.COMMA:
            self.advance()
            exprs.append(self.parse_expr())
        return exprs

    # -- expressions -----------------------------------------------------------

    def parse_expr(self):
        return self.parse_or()

    def parse_or(self):
        left = self.parse_and()
        while self.is_kw("OR"):
            tok = self.advance()
            left = N.BinaryOp("OR", left, self.parse_and(), pos=tok.pos)
        return left

    def parse_and(self):
        left = self.parse_not()
        while self.is_kw("AND"):
            tok = self.advance()
            left = N.BinaryOp("AND", left, self.parse_not(), pos=tok.pos)
        return left

    def parse_not(self):
        if self.is_kw("NOT"):
            tok = self.advance()
            return N.UnaryOp("NOT", self.parse_not(), pos=tok.pos)
        return self.parse_predicate()

    def parse_predicate(self):
        left = self.parse_additive()
        tok = self.cur

        if self.is_op(*COMPARISON_OPS):
            self.advance()
            return N.BinaryOp(tok.value, left, self.parse_additive(), pos=tok.pos)

        negated = False
        if self.is_kw("NOT") and self.peek().type == T.KEYWORD and \
                self.peek().value in ("IN", "LIKE", "BETWEEN"):
            self.advance()
            negated = True

        if self.accept_kw("IN"):
            self.expect(T.LPAREN, "'(' after IN", hint="write IN ('a', 'b', 'c')")
            if self.cur.type == T.RPAREN:
                self.error("IN list cannot be empty")
            items = self.parse_expr_list()
            self.expect(T.RPAREN, "')' to close the IN list")
            return N.InList(left, items, negated, pos=tok.pos)
        if self.accept_kw("LIKE"):
            return N.Like(left, self.parse_additive(), negated, pos=tok.pos)
        if self.accept_kw("BETWEEN"):
            low = self.parse_additive()
            self.expect_kw("AND", after="BETWEEN lower bound")
            high = self.parse_additive()
            return N.Between(left, low, high, negated, pos=tok.pos)
        if self.accept_kw("IS"):
            neg = bool(self.accept_kw("NOT"))
            if not self.is_kw("NULL"):
                self.error("expected NULL after IS%s, found %s"
                           % (" NOT" if neg else "", self.cur.describe()),
                           hint="use = or != to compare values")
            self.advance()
            return N.IsNull(left, neg, pos=tok.pos)
        return left

    def parse_additive(self):
        left = self.parse_term()
        while self.is_op("+", "-"):
            tok = self.advance()
            left = N.BinaryOp(tok.value, left, self.parse_term(), pos=tok.pos)
        return left

    def parse_term(self):
        left = self.parse_unary()
        while self.is_op("*", "/", "%"):
            tok = self.advance()
            left = N.BinaryOp(tok.value, left, self.parse_unary(), pos=tok.pos)
        return left

    def parse_unary(self):
        if self.is_op("-"):
            tok = self.advance()
            operand = self.parse_unary()
            if isinstance(operand, N.Literal) and isinstance(operand.value, (int, float)) \
                    and not isinstance(operand.value, bool):
                return N.Literal(-operand.value, pos=tok.pos)
            return N.UnaryOp("-", operand, pos=tok.pos)
        if self.is_op("+"):
            self.advance()
            return self.parse_unary()
        return self.parse_primary()

    def parse_primary(self):
        tok = self.cur

        if tok.type in (T.NUMBER, T.STRING):
            self.advance()
            return N.Literal(tok.value, pos=tok.pos)

        if tok.type == T.KEYWORD:
            if tok.value in ("TRUE", "FALSE", "NULL"):
                self.advance()
                value = {"TRUE": True, "FALSE": False, "NULL": None}[tok.value]
                return N.Literal(value, pos=tok.pos)
            if tok.value in AGGREGATES:
                if self.peek().type == T.LPAREN:
                    return self.parse_aggregate()
                # A column that happens to be called "count", "min", ...
                self.advance()
                return N.Column(tok.text, pos=tok.pos)

        if tok.type == T.LPAREN:
            self.advance()
            expr = self.parse_expr()
            if self.cur.type != T.RPAREN:
                self.error("expected ')' to close the '(' at line %d, column %d, found %s"
                           % (tok.line, tok.col, self.cur.describe()))
            self.advance()
            return expr

        if tok.type == T.IDENT:
            self.advance()
            if self.cur.type == T.LPAREN and not tok.quoted:
                return self.parse_call(tok)
            return N.Column(tok.value, quoted=tok.quoted, pos=tok.pos)

        # Nothing matched: produce the most helpful message we can.
        hint = None
        if self.prev is not None and self.prev.type == T.COMMA and \
                tok.type == T.KEYWORD and tok.value in CLAUSE_KEYWORDS:
            hint = "remove the trailing comma before %s" % tok.value
        elif self.prev is not None and self.prev.type == T.KEYWORD and \
                self.prev.value in ("SELECT", "DISTINCT") and self.is_kw("FROM"):
            hint = "SELECT needs at least one column, e.g. SELECT * FROM ..."
        elif tok.type == T.EOF:
            hint = "the query ended unexpectedly"
        self.error("expected an expression, found %s" % tok.describe(), hint=hint)

    def parse_aggregate(self):
        name_tok = self.advance()
        name = name_tok.value
        self.advance()  # (
        distinct = bool(self.accept_kw("DISTINCT"))
        if self.is_op("*"):
            star = self.cur
            if name != "COUNT":
                self.error("%s(*) is not valid, only COUNT accepts *" % name, star,
                           hint="pass a column, e.g. %s(salary)" % name)
            if distinct:
                self.error("COUNT(DISTINCT *) is not valid", star,
                           hint="use COUNT(DISTINCT column)")
            self.advance()
            arg = None
        elif self.cur.type == T.RPAREN:
            self.error("%s() requires an argument" % name,
                       hint="use COUNT(*) to count rows" if name == "COUNT" else None)
        else:
            arg = self.parse_expr()
        self.expect(T.RPAREN, "')' to close %s(" % name)
        return N.Aggregate(name, arg, distinct, pos=name_tok.pos)

    def parse_call(self, name_tok):
        self.advance()  # (
        args = []
        if self.cur.type != T.RPAREN:
            args = self.parse_expr_list()
        self.expect(T.RPAREN, "')' to close %s(" % name_tok.text)
        return N.FuncCall(name_tok.value.upper(), args, pos=name_tok.pos)


def parse(source):
    """Parse a SQL string into a ``nodes.Select`` AST."""
    return Parser(tokenize(source), source).parse_query()
