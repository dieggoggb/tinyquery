"""Hand-written SQL lexer.

Turns a SQL string into a flat list of Token objects. Each token remembers
the line and column where it started so that later stages can point at the
exact spot of an error.

One non-standard rule: the word right after FROM is lexed as a PATH token,
so file names such as ``employees.csv`` or ``data/sales-2024.tsv`` do not
need quoting. Quoted paths ('my data.csv') work too.
"""

from .errors import LexError

KEYWORDS = frozenset(
    """
    SELECT FROM WHERE GROUP BY ORDER ASC DESC LIMIT OFFSET
    AND OR NOT IN LIKE AS IS NULL TRUE FALSE BETWEEN DISTINCT HAVING
    COUNT SUM AVG MIN MAX
    """.split()
)

AGGREGATES = frozenset(["COUNT", "SUM", "AVG", "MIN", "MAX"])

# Characters that end an unquoted file path after FROM.
_PATH_STOP = set(";,()")


class T:
    """Token types."""

    KEYWORD = "KEYWORD"
    IDENT = "IDENT"
    NUMBER = "NUMBER"
    STRING = "STRING"
    PATH = "PATH"
    OP = "OP"
    COMMA = "COMMA"
    LPAREN = "LPAREN"
    RPAREN = "RPAREN"
    SEMI = "SEMI"
    EOF = "EOF"


class Token(object):
    __slots__ = ("type", "value", "text", "line", "col", "quoted")

    def __init__(self, type, value, text, line, col, quoted=False):
        self.type = type      # one of the T.* constants
        self.value = value    # normalized value (upper-cased keyword, int, str...)
        self.text = text      # the exact source text
        self.line = line
        self.col = col
        self.quoted = quoted  # identifier written as "name" or `name`

    @property
    def pos(self):
        return (self.line, self.col)

    def describe(self):
        """Short description used in parser error messages."""
        if self.type == T.EOF:
            return "end of query"
        if self.type == T.KEYWORD:
            return "keyword %s" % self.value
        if self.type == T.STRING:
            return "string %s" % self.text
        if self.type == T.NUMBER:
            return "number %s" % self.text
        if self.type == T.IDENT:
            return "identifier %s" % (self.text if self.quoted else "'%s'" % self.text)
        return "'%s'" % self.text

    def __repr__(self):
        return "Token(%s, %r, %d:%d)" % (self.type, self.value, self.line, self.col)


class Lexer(object):
    def __init__(self, source):
        self.src = source
        self.n = len(source)
        self.i = 0
        self.line = 1
        self.col = 1
        self.tokens = []

    # -- low level cursor helpers -------------------------------------------

    def peek(self, k=0):
        j = self.i + k
        return self.src[j] if j < self.n else ""

    def advance(self):
        ch = self.src[self.i]
        self.i += 1
        if ch == "\n":
            self.line += 1
            self.col = 1
        else:
            self.col += 1
        return ch

    def error(self, message, line, col, length=1, hint=None):
        raise LexError(message, (line, col), length, hint, self.src)

    def emit(self, type, value, start, line, col, quoted=False):
        tok = Token(type, value, self.src[start:self.i], line, col, quoted)
        self.tokens.append(tok)
        return tok

    # -- main loop -------------------------------------------------------------

    def tokenize(self):
        while True:
            self.skip_trivia()
            if self.i >= self.n:
                self.tokens.append(Token(T.EOF, None, "", self.line, self.col))
                return self.tokens

            start, line, col = self.i, self.line, self.col
            ch = self.peek()

            if ch.isalpha() or ch == "_":
                self.lex_word(start, line, col)
            elif ch.isdigit() or (ch == "." and self.peek(1).isdigit()):
                self.lex_number(start, line, col)
            elif ch == "'":
                value = self.read_quoted("'", line, col, "string literal")
                self.emit(T.STRING, value, start, line, col)
            elif ch in "\"`":
                value = self.read_quoted(ch, line, col, "quoted identifier")
                if not value:
                    self.error("empty quoted identifier", line, col, 2)
                self.emit(T.IDENT, value, start, line, col, quoted=True)
            elif ch == ",":
                self.advance()
                self.emit(T.COMMA, ",", start, line, col)
            elif ch == "(":
                self.advance()
                self.emit(T.LPAREN, "(", start, line, col)
            elif ch == ")":
                self.advance()
                self.emit(T.RPAREN, ")", start, line, col)
            elif ch == ";":
                self.advance()
                self.emit(T.SEMI, ";", start, line, col)
            else:
                self.lex_operator(start, line, col)

    def skip_trivia(self):
        """Skip whitespace, -- line comments and /* block */ comments."""
        while self.i < self.n:
            ch = self.peek()
            if ch.isspace():
                self.advance()
            elif ch == "-" and self.peek(1) == "-":
                while self.i < self.n and self.peek() != "\n":
                    self.advance()
            elif ch == "/" and self.peek(1) == "*":
                line, col = self.line, self.col
                self.advance()
                self.advance()
                while not (self.peek() == "*" and self.peek(1) == "/"):
                    if self.i >= self.n:
                        self.error("unterminated block comment", line, col, 2,
                                   hint="close it with */")
                    self.advance()
                self.advance()
                self.advance()
            else:
                return

    # -- token kinds ----------------------------------------------------------

    def lex_word(self, start, line, col):
        while self.i < self.n and (self.peek().isalnum() or self.peek() == "_"):
            self.advance()
        word = self.src[start:self.i]
        upper = word.upper()
        if upper in KEYWORDS:
            self.emit(T.KEYWORD, upper, start, line, col)
            if upper == "FROM":
                self.lex_path()
        else:
            self.emit(T.IDENT, word, start, line, col)

    def lex_path(self):
        """Lex the table reference following FROM as a PATH token."""
        self.skip_trivia()
        if self.i >= self.n:
            return
        start, line, col = self.i, self.line, self.col
        ch = self.peek()
        if ch in "'\"`":
            value = self.read_quoted(ch, line, col, "file name")
            self.emit(T.PATH, value, start, line, col)
            return
        j = self.i
        while j < self.n and not self.src[j].isspace() and self.src[j] not in _PATH_STOP:
            j += 1
        word = self.src[self.i:j]
        # `SELECT * FROM WHERE ...` - let the parser complain about the keyword.
        if not word or word.upper() in KEYWORDS:
            return
        while self.i < j:
            self.advance()
        self.emit(T.PATH, word, start, line, col)

    def lex_number(self, start, line, col):
        is_float = False
        while self.peek().isdigit():
            self.advance()
        if self.peek() == "." and (self.peek(1).isdigit() or not self.peek(1).isalpha()):
            is_float = True
            self.advance()
            while self.peek().isdigit():
                self.advance()
        if self.peek() in ("e", "E"):
            nxt = self.peek(1)
            if nxt.isdigit() or (nxt in "+-" and self.peek(2).isdigit()):
                is_float = True
                self.advance()
                if self.peek() in "+-":
                    self.advance()
                while self.peek().isdigit():
                    self.advance()
        if self.peek().isalpha() or self.peek() == "_":
            while self.peek().isalnum() or self.peek() == "_":
                self.advance()
            text = self.src[start:self.i]
            self.error("invalid number literal '%s'" % text, line, col, len(text),
                       hint="identifiers cannot start with a digit; quote it as \"%s\"" % text)
        text = self.src[start:self.i]
        value = float(text) if is_float else int(text)
        self.emit(T.NUMBER, value, start, line, col)

    def read_quoted(self, quote, line, col, what):
        """Read a quoted run; a doubled quote ('') is an escaped quote."""
        self.advance()  # opening quote
        parts = []
        while True:
            if self.i >= self.n:
                self.error("unterminated %s" % what, line, col,
                           hint="close it with a matching %s" % quote)
            ch = self.advance()
            if ch == quote:
                if self.peek() == quote:
                    self.advance()
                    parts.append(quote)
                    continue
                return "".join(parts)
            parts.append(ch)

    def lex_operator(self, start, line, col):
        ch = self.peek()
        two = ch + self.peek(1)
        if two in ("!=", "<>", "<=", ">=", "=="):
            self.advance()
            self.advance()
            value = {"<>": "!=", "==": "="}.get(two, two)
            self.emit(T.OP, value, start, line, col)
        elif ch in "=<>+-*/%":
            self.advance()
            self.emit(T.OP, ch, start, line, col)
        elif ch == "!":
            self.error("unexpected character '!'", line, col, hint="did you mean '!='?")
        elif ch == '"':  # unreachable (handled above) but kept for clarity
            self.error("unexpected character '\"'", line, col)
        else:
            hint = None
            if ch in "&|":
                hint = "use AND / OR for boolean logic"
            self.error("unexpected character %r" % ch, line, col, hint=hint)


def tokenize(source):
    """Tokenize ``source`` and return a list of tokens ending with EOF."""
    return Lexer(source).tokenize()
