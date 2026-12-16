"""tinyquery - run SQL on CSV, TSV and JSON files. Pure Python, zero dependencies.

Library use::

    >>> from tinyquery import execute
    >>> result = execute("SELECT dept, COUNT(*) FROM examples/employees.csv GROUP BY dept")
    >>> result.columns
    ['dept', 'COUNT(*)']
"""

__version__ = "0.1.0"

from .engine import Result, execute, run  # noqa: E402
from .errors import DataError, LexError, ParseError, QueryError, TinyQueryError  # noqa: E402
from .lexer import tokenize  # noqa: E402
from .parser import parse  # noqa: E402

__all__ = [
    "execute", "run", "parse", "tokenize", "Result",
    "TinyQueryError", "LexError", "ParseError", "QueryError", "DataError",
    "__version__",
]
