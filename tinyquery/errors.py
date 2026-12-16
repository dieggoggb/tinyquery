"""Error types for tinyquery.

Every error can carry a source position (line, column) and render itself
compiler-style, with the offending line of SQL and a caret underneath:

    syntax error: unexpected character '#'
     --> line 1, column 8
      |
    1 | SELECT # FROM employees.csv
      |        ^
"""


class TinyQueryError(Exception):
    """Base class for every error raised by tinyquery."""

    kind = "error"

    def __init__(self, message, pos=None, length=1, hint=None, source=None):
        super().__init__(message)
        self.message = message
        self.pos = pos            # (line, column), both 1-based, or None
        self.length = max(1, length or 1)
        self.hint = hint
        self.source = source      # the full SQL text, attached late if needed

    @property
    def line(self):
        return self.pos[0] if self.pos else None

    @property
    def column(self):
        return self.pos[1] if self.pos else None

    def __str__(self):
        if self.pos:
            return "%s (line %d, column %d)" % (self.message, self.pos[0], self.pos[1])
        return self.message

    def render(self):
        """Return a multi-line, human friendly diagnostic."""
        out = ["%s: %s" % (self.kind, self.message)]
        gutter = ""
        if self.pos is not None and self.source is not None:
            line, col = self.pos
            lines = self.source.split("\n")
            if 1 <= line <= len(lines):
                text = lines[line - 1].rstrip("\r")
                num = str(line)
                gutter = " " * len(num)
                # Keep tabs so the caret lines up with the original text.
                prefix = "".join("\t" if ch == "\t" else " " for ch in text[: col - 1])
                out.append("%s--> line %d, column %d" % (gutter, line, col))
                out.append("%s |" % gutter)
                out.append("%s | %s" % (num, text))
                out.append("%s | %s%s" % (gutter, prefix, "^" * self.length))
        if self.hint:
            out.append("%s = hint: %s" % (gutter, self.hint))
        return "\n".join(out)


class LexError(TinyQueryError):
    """Raised by the lexer on characters it cannot tokenize."""

    kind = "syntax error"


class ParseError(TinyQueryError):
    """Raised by the parser when the token stream is not valid SQL."""

    kind = "syntax error"


class QueryError(TinyQueryError):
    """Raised by the engine: unknown columns, bad aggregates, type errors."""

    kind = "query error"


class DataError(TinyQueryError):
    """Raised while loading input data: missing files, malformed CSV/JSON."""

    kind = "data error"
