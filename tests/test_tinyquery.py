"""tinyquery test suite. Run with: python -m unittest discover tests"""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tinyquery import execute, parse, tokenize  # noqa: E402
from tinyquery import nodes as N  # noqa: E402
from tinyquery.cli import main  # noqa: E402
from tinyquery.errors import DataError, LexError, ParseError, QueryError  # noqa: E402
from tinyquery.formatter import render_csv, render_json, render_table  # noqa: E402
from tinyquery.lexer import T  # noqa: E402
from tinyquery.sources import infer_column, parse_text  # noqa: E402

EXAMPLES = os.path.join(ROOT, "examples")


def q(sql, stdin=None):
    return execute(sql, stdin=stdin, base_dir=EXAMPLES)


def rows(sql, stdin=None):
    return q(sql, stdin).rows


def col(sql, stdin=None):
    return [r[0] for r in rows(sql, stdin)]


# ---------------------------------------------------------------------------------------
# Lexer
# ---------------------------------------------------------------------------------------


class TestLexer(unittest.TestCase):
    def types(self, sql):
        return [t.type for t in tokenize(sql)]

    def values(self, sql):
        return [t.value for t in tokenize(sql)][:-1]

    def test_keywords_are_case_insensitive(self):
        toks = tokenize("select Distinct from_x")
        self.assertEqual(toks[0].type, T.KEYWORD)
        self.assertEqual(toks[0].value, "SELECT")
        self.assertEqual(toks[1].value, "DISTINCT")
        self.assertEqual(toks[2].type, T.IDENT)
        self.assertEqual(toks[2].value, "from_x")

    def test_all_required_keywords(self):
        words = ("SELECT FROM WHERE GROUP BY ORDER ASC DESC LIMIT AND OR NOT IN LIKE AS "
                 "COUNT SUM AVG MIN MAX").split()
        for tok in tokenize(" ".join(w.lower() for w in words if w != "FROM"))[:-1]:
            self.assertEqual(tok.type, T.KEYWORD, tok)

    def test_operators(self):
        vals = self.values("= != <> < <= > >= + - * / %")
        self.assertEqual(vals, ["=", "!=", "!=", "<", "<=", ">", ">=", "+", "-", "*", "/", "%"])

    def test_numbers(self):
        self.assertEqual(self.values("42 3.14 .5 1e3 2.5E-2 7."), [42, 3.14, 0.5, 1000.0, 0.025, 7.0])
        self.assertIsInstance(tokenize("42")[0].value, int)

    def test_strings_with_escaped_quote(self):
        tok = tokenize("'it''s'")[0]
        self.assertEqual(tok.type, T.STRING)
        self.assertEqual(tok.value, "it's")

    def test_quoted_identifiers(self):
        toks = tokenize('"first name" `last name`')
        self.assertEqual([t.value for t in toks[:2]], ["first name", "last name"])
        self.assertTrue(all(t.type == T.IDENT and t.quoted for t in toks[:2]))

    def test_path_after_from(self):
        toks = tokenize("SELECT * FROM data/sales-2024.v2.csv WHERE x = 1")
        path = toks[3]
        self.assertEqual(path.type, T.PATH)
        self.assertEqual(path.value, "data/sales-2024.v2.csv")
        self.assertEqual(toks[4].value, "WHERE")

    def test_quoted_path_after_from(self):
        toks = tokenize("SELECT * FROM 'my data.csv'")
        self.assertEqual((toks[3].type, toks[3].value), (T.PATH, "my data.csv"))

    def test_path_stops_at_semicolon(self):
        toks = tokenize("SELECT * FROM t.csv;")
        self.assertEqual(toks[3].value, "t.csv")
        self.assertEqual(toks[4].type, T.SEMI)

    def test_comments_are_skipped(self):
        sql = "SELECT a -- trailing comment\n, /* block\ncomment */ b FROM t"
        self.assertEqual(self.values(sql)[:4], ["SELECT", "a", ",", "b"])

    def test_line_and_column_tracking(self):
        toks = tokenize("SELECT a,\n  b\nFROM t")
        b = toks[3]
        self.assertEqual((b.value, b.line, b.col), ("b", 2, 3))
        self.assertEqual((toks[4].line, toks[4].col), (3, 1))

    def test_unexpected_character(self):
        with self.assertRaises(LexError) as ctx:
            tokenize("SELECT # FROM t")
        self.assertEqual(ctx.exception.pos, (1, 8))
        rendered = ctx.exception.render()
        self.assertIn("unexpected character '#'", rendered)
        self.assertIn("1 | SELECT # FROM t", rendered)
        self.assertIn("  |        ^", rendered)

    def test_unterminated_string_points_at_opening_quote(self):
        with self.assertRaises(LexError) as ctx:
            tokenize("SELECT * FROM t WHERE\n  name = 'Alice")
        self.assertEqual(ctx.exception.pos, (2, 10))
        self.assertIn("unterminated string literal", ctx.exception.message)

    def test_invalid_number(self):
        with self.assertRaises(LexError) as ctx:
            tokenize("SELECT 12abc")
        self.assertIn("invalid number literal '12abc'", ctx.exception.message)
        self.assertEqual(ctx.exception.length, 5)

    def test_bang_hint(self):
        with self.assertRaises(LexError) as ctx:
            tokenize("SELECT a ! b")
        self.assertIn("!=", ctx.exception.hint)

    def test_unterminated_block_comment(self):
        with self.assertRaises(LexError):
            tokenize("SELECT 1 /* never closed")


# ---------------------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------------------


class TestParser(unittest.TestCase):
    def test_full_query_shape(self):
        ast = parse("SELECT DISTINCT dept, AVG(salary) AS avg_sal FROM employees.csv "
                    "WHERE age > 30 GROUP BY dept HAVING COUNT(*) > 1 "
                    "ORDER BY avg_sal DESC, dept LIMIT 3 OFFSET 1;")
        self.assertTrue(ast.distinct)
        self.assertEqual(ast.source.name, "employees.csv")
        self.assertEqual(ast.columns[1].alias, "avg_sal")
        self.assertEqual(ast.columns[1].expr, N.Aggregate("AVG", N.Column("salary")))
        self.assertEqual(ast.where, N.BinaryOp(">", N.Column("age"), N.Literal(30)))
        self.assertEqual(ast.group_by, [N.Column("dept")])
        self.assertIsInstance(ast.having, N.BinaryOp)
        self.assertEqual([o.desc for o in ast.order_by], [True, False])
        self.assertEqual((ast.limit, ast.offset), (3, 1))

    def test_precedence_and_over_or(self):
        ast = parse("SELECT * FROM t WHERE a = 1 OR b = 2 AND c = 3")
        self.assertEqual(ast.where.op, "OR")
        self.assertEqual(ast.where.right.op, "AND")

    def test_precedence_mul_over_add(self):
        expr = parse("SELECT 1 + 2 * 3").columns[0].expr
        self.assertEqual(expr.op, "+")
        self.assertEqual(expr.right.op, "*")

    def test_parentheses(self):
        expr = parse("SELECT (1 + 2) * 3").columns[0].expr
        self.assertEqual(expr.op, "*")
        self.assertEqual(expr.left.op, "+")

    def test_not_in_like_between_is_null(self):
        w = parse("SELECT * FROM t WHERE a NOT IN (1, 2) AND b NOT LIKE 'x%' "
                  "AND c BETWEEN 1 AND 5 AND d IS NOT NULL").where
        self.assertEqual(w.right, N.IsNull(N.Column("d"), negated=True))
        self.assertIsInstance(w.left.right, N.Between)
        self.assertTrue(w.left.left.right.negated)
        self.assertEqual(w.left.left.left, N.InList(N.Column("a"), [N.Literal(1), N.Literal(2)], True))

    def test_negative_literal_folding(self):
        self.assertEqual(parse("SELECT -5").columns[0].expr, N.Literal(-5))

    def test_count_star_and_distinct(self):
        cols = parse("SELECT COUNT(*), COUNT(DISTINCT dept) FROM t").columns
        self.assertEqual(cols[0].expr, N.Aggregate("COUNT", None))
        self.assertTrue(cols[1].expr.distinct)

    def test_implicit_alias(self):
        self.assertEqual(parse("SELECT salary pay FROM t").columns[0].alias, "pay")

    def test_keyword_alias_after_as(self):
        cols = parse("SELECT COUNT(*) AS count, AVG(x) AS avg FROM t ORDER BY count").columns
        self.assertEqual([c.alias for c in cols], ["count", "avg"])

    def test_aggregate_name_as_column(self):
        self.assertEqual(parse("SELECT count FROM t").columns[0].expr, N.Column("count"))

    def test_from_is_optional(self):
        self.assertIsNone(parse("SELECT 1").source)

    def test_format_expr_roundtrip(self):
        sql = "(a + b) * c - -d"
        expr = parse("SELECT " + sql).columns[0].expr
        self.assertEqual(N.format_expr(expr), "(a + b) * c - -d")
        self.assertEqual(N.format_expr(parse("SELECT AVG(salary)").columns[0].expr), "AVG(salary)")

    def test_dump_ast(self):
        text = N.dump(parse("SELECT name FROM t WHERE x > 1"))
        self.assertIn("Select", text)
        self.assertIn("BinaryOp >", text)
        self.assertIn("from: t", text)

    def assertParseError(self, sql, message, pos=None, hint=None):
        with self.assertRaises(ParseError) as ctx:
            parse(sql)
        err = ctx.exception
        self.assertIn(message, err.message)
        if pos is not None:
            self.assertEqual(err.pos, pos)
        if hint is not None:
            self.assertIn(hint, err.hint or "")
        return err

    def test_error_empty_query(self):
        self.assertParseError("   ", "empty query")

    def test_error_not_select(self):
        self.assertParseError("DELETE FROM t", "expected SELECT", (1, 1))

    def test_error_missing_columns(self):
        self.assertParseError("SELECT FROM t", "expected an expression", (1, 8),
                              hint="at least one column")

    def test_error_trailing_comma(self):
        self.assertParseError("SELECT a, FROM t", "expected an expression", (1, 11),
                              hint="trailing comma")

    def test_error_missing_table(self):
        self.assertParseError("SELECT * FROM", "expected a file name after FROM")
        self.assertParseError("SELECT * FROM WHERE a = 1", "expected a file name after FROM", (1, 15))

    def test_error_group_without_by(self):
        self.assertParseError("SELECT a FROM t GROUP a", "expected BY after GROUP", (1, 23))

    def test_error_unclosed_paren(self):
        err = self.assertParseError("SELECT (1 + 2 FROM t", "expected ')'")
        self.assertIn("line 1, column 8", err.message)

    def test_error_clause_order(self):
        self.assertParseError("SELECT a FROM t ORDER BY a WHERE a > 1", "unexpected keyword WHERE",
                              hint="clauses must appear in this order")

    def test_error_bad_limit(self):
        self.assertParseError("SELECT a FROM t LIMIT 'ten'", "LIMIT expects a non-negative integer")
        self.assertParseError("SELECT a FROM t LIMIT 2.5", "LIMIT expects a non-negative integer")

    def test_error_sum_star(self):
        self.assertParseError("SELECT SUM(*) FROM t", "only COUNT accepts *", (1, 12))

    def test_error_empty_aggregate(self):
        self.assertParseError("SELECT COUNT() FROM t", "COUNT() requires an argument",
                              hint="COUNT(*)")

    def test_error_is_without_null(self):
        self.assertParseError("SELECT a FROM t WHERE a IS 5", "expected NULL after IS")

    def test_error_dangling_operator(self):
        self.assertParseError("SELECT a FROM t WHERE a >", "expected an expression, found end of query")

    def test_error_missing_comma_hint(self):
        self.assertParseError("SELECT a b c FROM t", "unexpected identifier 'c'", hint="comma")

    def test_error_position_on_second_line(self):
        err = self.assertParseError("SELECT name\nFROM t\nWHERE AND", "expected an expression", (3, 7))
        self.assertIn("3 | WHERE AND", err.render())


# ---------------------------------------------------------------------------------------
# Type inference & data sources
# ---------------------------------------------------------------------------------------


class TestTypeInference(unittest.TestCase):
    def test_int_column(self):
        self.assertEqual(infer_column(["1", "-2", " 3 "]), [1, -2, 3])

    def test_mixed_int_float_becomes_float(self):
        out = infer_column(["1", "2.5"])
        self.assertEqual(out, [1.0, 2.5])
        self.assertIsInstance(out[0], float)

    def test_bool_column(self):
        self.assertEqual(infer_column(["true", "FALSE", "True"]), [True, False, True])

    def test_nulls(self):
        self.assertEqual(infer_column(["1", "", "null", "NULL"]), [1, None, None, None])
        self.assertEqual(infer_column(["", ""]), [None, None])

    def test_mixed_falls_back_to_text(self):
        self.assertEqual(infer_column(["1", "abc"]), ["1", "abc"])
        self.assertEqual(infer_column(["true", "1"]), ["true", "1"])

    def test_leading_zeros_stay_text(self):
        self.assertEqual(infer_column(["02108", "94103"]), ["02108", "94103"])
        self.assertEqual(infer_column(["0", "10"]), [0, 10])
        self.assertEqual(infer_column(["0.5"]), [0.5])

    def test_employees_types(self):
        r = rows("SELECT id, salary, remote, name, bonus FROM employees.csv WHERE id = 3")[0]
        self.assertEqual(r, (3, 72000, False, "Carol White", None))
        self.assertIsInstance(r[0], int)
        self.assertIsInstance(r[2], bool)

    def test_quoted_csv_field_with_comma(self):
        self.assertEqual(col("SELECT name FROM employees.csv WHERE id = 16"), ["Paul O'Neil, Jr."])

    def test_tsv_and_leading_zero_zip(self):
        res = q("SELECT city, zip, population FROM cities.tsv WHERE state = 'MA'")
        self.assertEqual(res.rows, [("Boston", "02108", 653833)])

    def test_json_file(self):
        res = q("SELECT name, price, tags, discontinued FROM products.json WHERE sku = 'A-100'")
        self.assertEqual(res.rows, [("Mechanical Keyboard", 89.99, '["usb","rgb"]', None)])

    def test_json_wrapped_object_and_lines(self):
        t = parse_text('{"items": [{"a": 1}, {"a": 2, "b": "x"}]}', None, "x")
        self.assertEqual((t.columns, t.rows), (["a", "b"], [(1, None), (2, "x")]))
        t = parse_text('{"a": 1}\n{"a": 2}\n', "json", "x")
        self.assertEqual(t.rows, [(1,), (2,)])

    def test_table_name_without_extension(self):
        self.assertEqual(len(rows("SELECT * FROM employees")), 16)

    def test_stdin_csv_and_sniffed_tsv(self):
        self.assertEqual(rows("SELECT b FROM stdin WHERE a = 2", stdin="a,b\n1,x\n2,y\n"), [("y",)])
        self.assertEqual(rows("SELECT b FROM stdin", stdin="a\tb\n1\tx, y\n"), [("x, y",)])
        self.assertEqual(rows("SELECT a FROM stdin", stdin='[{"a": true}]'), [(True,)])

    def test_header_cleanup(self):
        t = parse_text("a,a, ,b\n1,2,3,4\n", "csv", "x")
        self.assertEqual(t.columns, ["a", "a_2", "column_3", "b"])

    def test_short_rows_are_padded_with_null(self):
        self.assertEqual(rows("SELECT b FROM stdin", stdin="a,b\n1\n"), [(None,)])

    def test_long_row_is_an_error(self):
        with self.assertRaises(DataError) as ctx:
            q("SELECT * FROM stdin", stdin="a,b\n1,2\n1,2,3\n")
        self.assertIn("line 3: expected 2 fields but found 3", ctx.exception.message)

    def test_missing_file(self):
        with self.assertRaises(DataError) as ctx:
            q("SELECT * FROM employes.csv")
        err = ctx.exception
        self.assertIn("file not found", err.message)
        self.assertIn("employees.csv", err.hint)
        self.assertEqual(err.pos, (1, 15))

    def test_empty_input(self):
        with self.assertRaises(DataError):
            q("SELECT * FROM stdin", stdin="")

    def test_invalid_json(self):
        with self.assertRaises(DataError) as ctx:
            q("SELECT * FROM stdin", stdin='[{"a": 1,]')
        self.assertIn("invalid JSON", ctx.exception.message)


# ---------------------------------------------------------------------------------------
# Engine: filtering, expressions, NULL semantics
# ---------------------------------------------------------------------------------------


class TestFiltering(unittest.TestCase):
    def test_select_star(self):
        res = q("SELECT * FROM employees.csv")
        self.assertEqual(len(res), 16)
        self.assertEqual(res.columns[:3], ["id", "name", "dept"])

    def test_where_comparison(self):
        self.assertEqual(sorted(col("SELECT id FROM employees.csv WHERE salary > 100000")), [1, 5, 9, 12])

    def test_where_and_or_not(self):
        ids = col("SELECT id FROM employees.csv WHERE (dept = 'Sales' OR dept = 'HR') "
                  "AND NOT remote")
        self.assertEqual(ids, [6, 13, 14])

    def test_not_equal_both_spellings(self):
        a = col("SELECT id FROM employees.csv WHERE dept != 'Engineering'")
        b = col("SELECT id FROM employees.csv WHERE dept <> 'Engineering'")
        self.assertEqual(a, b)
        self.assertEqual(len(a), 11)

    def test_in_and_not_in(self):
        self.assertEqual(len(rows("SELECT * FROM employees.csv WHERE city IN ('Austin', 'Chicago')")), 7)
        self.assertEqual(len(rows("SELECT * FROM employees.csv WHERE city NOT IN ('Austin', 'Chicago')")), 9)

    def test_like_is_case_insensitive(self):
        names = col("SELECT name FROM employees.csv WHERE name LIKE '%SON%'")
        self.assertEqual(names, ["Alice Johnson", "Henry Wilson", "Mia Anderson", "Olivia Jackson"])
        self.assertEqual(col("SELECT name FROM employees.csv WHERE name LIKE '_ve %'"), ["Eve Davis"])
        self.assertEqual(len(col("SELECT name FROM employees.csv WHERE name NOT LIKE '%son'")), 12)

    def test_like_escapes_regex_characters(self):
        self.assertEqual(rows("SELECT a FROM stdin WHERE a LIKE 'a.c'", stdin="a\na.c\nabc\n"), [("a.c",)])

    def test_between(self):
        self.assertEqual(col("SELECT id FROM employees.csv WHERE age BETWEEN 30 AND 40"),
                         [1, 6, 7, 9, 11, 14, 15])
        self.assertEqual(len(rows("SELECT * FROM employees.csv WHERE age NOT BETWEEN 30 AND 40")), 9)

    def test_is_null(self):
        self.assertEqual(col("SELECT id FROM employees.csv WHERE bonus IS NULL"), [3, 7, 13])
        self.assertEqual(len(rows("SELECT id FROM employees.csv WHERE bonus IS NOT NULL")), 13)

    def test_null_comparisons_are_not_true(self):
        # bonus = NULL is never true, and neither is its negation.
        self.assertEqual(rows("SELECT id FROM employees.csv WHERE bonus = NULL"), [])
        self.assertEqual(len(rows("SELECT id FROM employees.csv WHERE NOT (bonus > 5000)")), 3)

    def test_three_valued_logic(self):
        self.assertEqual(rows("SELECT NULL AND FALSE, NULL OR TRUE, NULL AND TRUE, NOT NULL"),
                         [(False, True, None, None)])

    def test_boolean_column_filter(self):
        self.assertEqual(len(rows("SELECT * FROM employees.csv WHERE remote")), 8)
        self.assertEqual(len(rows("SELECT * FROM employees.csv WHERE remote = true")), 8)

    def test_arithmetic_and_alias(self):
        res = q("SELECT name, salary + bonus AS total, salary * 2 FROM employees.csv WHERE id = 1")
        self.assertEqual(res.columns, ["name", "total", "salary * 2"])
        self.assertEqual(res.rows, [("Alice Johnson", 140000, 250000)])

    def test_arithmetic_with_null_is_null(self):
        self.assertEqual(rows("SELECT salary + bonus FROM employees.csv WHERE id = 3"), [(None,)])

    def test_division(self):
        self.assertEqual(rows("SELECT 7 / 2, 7 % 3, 1 / 0, -7 % 3"), [(3.5, 1, None, -1)])

    def test_numeric_string_comparison(self):
        self.assertEqual(len(rows("SELECT * FROM employees.csv WHERE salary > '100000'")), 4)

    def test_string_concatenation(self):
        self.assertEqual(rows("SELECT 'tiny' + 'query'"), [("tinyquery",)])

    def test_case_insensitive_column_names(self):
        self.assertEqual(col("SELECT NAME FROM employees.csv WHERE ID = 5"), ["Eve Davis"])

    def test_quoted_column_names(self):
        res = q('SELECT "first name" FROM stdin', stdin='"first name",x\nAda,1\n')
        self.assertEqual(res.rows, [("Ada",)])

    def test_scalar_functions(self):
        self.assertEqual(rows("SELECT UPPER(name), LOWER(dept), LENGTH(city), ABS(-3), "
                              "ROUND(2.5), ROUND(3.14159, 2), COALESCE(bonus, 0) "
                              "FROM employees.csv WHERE id = 3"),
                         [("CAROL WHITE", "marketing", 8, 3, 3, 3.14, 0)])

    def test_select_without_from(self):
        res = q("SELECT 1 + 1 AS two, 'hi'")
        self.assertEqual((res.columns, res.rows), (["two", "'hi'"], [(2, "hi")]))


# ---------------------------------------------------------------------------------------
# Engine: aggregates and GROUP BY
# ---------------------------------------------------------------------------------------


class TestAggregates(unittest.TestCase):
    def test_global_aggregates(self):
        self.assertEqual(rows("SELECT COUNT(*), SUM(salary), MIN(salary), MAX(salary) FROM employees.csv"),
                         [(16, 1391000, 59000, 142000)])

    def test_avg(self):
        self.assertAlmostEqual(rows("SELECT AVG(salary) FROM employees.csv")[0][0], 1391000 / 16)

    def test_aggregates_skip_nulls(self):
        self.assertEqual(rows("SELECT COUNT(bonus), SUM(bonus), COUNT(*) FROM employees.csv"),
                         [(13, 134000, 16)])

    def test_count_distinct(self):
        self.assertEqual(rows("SELECT COUNT(DISTINCT dept), COUNT(DISTINCT city) FROM employees.csv"),
                         [(5, 5)])

    def test_group_by(self):
        res = q("SELECT dept, COUNT(*) AS n, AVG(salary) AS avg FROM employees.csv "
                "GROUP BY dept ORDER BY dept")
        self.assertEqual(res.columns, ["dept", "n", "avg"])
        self.assertEqual(res.rows, [
            ("Design", 2, 90500.0),
            ("Engineering", 5, 117000.0),
            ("HR", 2, 64500.0),
            ("Marketing", 3, 73000.0),
            ("Sales", 4, 69250.0),
        ])

    def test_group_by_multiple_columns(self):
        res = rows("SELECT dept, remote, COUNT(*) FROM employees.csv "
                   "WHERE dept = 'Engineering' GROUP BY dept, remote ORDER BY remote")
        self.assertEqual(res, [("Engineering", False, 2), ("Engineering", True, 3)])

    def test_having(self):
        self.assertEqual(col("SELECT dept FROM employees.csv GROUP BY dept "
                             "HAVING COUNT(*) >= 4 ORDER BY dept"), ["Engineering", "Sales"])

    def test_having_with_alias(self):
        self.assertEqual(col("SELECT dept, AVG(salary) AS a FROM employees.csv GROUP BY dept "
                             "HAVING a > 80000 ORDER BY a DESC"), ["Engineering", "Design"])

    def test_group_by_ordinal_and_alias(self):
        a = rows("SELECT city, COUNT(*) FROM employees.csv GROUP BY 1 ORDER BY 2 DESC, 1")
        b = rows("SELECT city AS c, COUNT(*) FROM employees.csv GROUP BY c ORDER BY 2 DESC, 1")
        self.assertEqual(a, b)
        self.assertEqual(a[0], ("Austin", 4))

    def test_group_by_expression(self):
        res = rows("SELECT UPPER(dept), COUNT(*) FROM employees.csv GROUP BY UPPER(dept) ORDER BY 1 LIMIT 1")
        self.assertEqual(res, [("DESIGN", 2)])

    def test_aggregate_expression(self):
        self.assertEqual(rows("SELECT ROUND(AVG(salary) / 1000, 1) FROM employees.csv WHERE dept = 'Sales'"),
                         [(69.3,)])

    def test_aggregates_on_empty_input(self):
        self.assertEqual(rows("SELECT COUNT(*), SUM(salary), AVG(salary), MAX(name) "
                              "FROM employees.csv WHERE 1 = 0"), [(0, None, None, None)])

    def test_group_by_on_empty_input_has_no_rows(self):
        self.assertEqual(rows("SELECT dept, COUNT(*) FROM employees.csv WHERE 1 = 0 GROUP BY dept"), [])

    def test_min_max_on_text(self):
        self.assertEqual(rows("SELECT MIN(name), MAX(city) FROM employees.csv"),
                         [("Alice Johnson", "Seattle")])

    def test_order_by_aggregate_not_selected(self):
        self.assertEqual(col("SELECT dept FROM employees.csv GROUP BY dept ORDER BY SUM(salary) DESC LIMIT 1"),
                         ["Engineering"])

    def test_null_group(self):
        res = rows("SELECT b, COUNT(*) FROM stdin GROUP BY b ORDER BY b", stdin="a,b\n1,x\n2,\n3,\n")
        self.assertEqual(res, [("x", 1), (None, 2)])

    def test_error_ungrouped_column(self):
        with self.assertRaises(QueryError) as ctx:
            q("SELECT name, COUNT(*) FROM employees.csv GROUP BY dept")
        self.assertIn("column 'name' must appear in GROUP BY", ctx.exception.message)
        self.assertEqual(ctx.exception.pos, (1, 8))

    def test_error_aggregate_in_where(self):
        with self.assertRaises(QueryError) as ctx:
            q("SELECT * FROM employees.csv WHERE COUNT(*) > 1")
        self.assertIn("not allowed in WHERE", ctx.exception.message)
        self.assertIn("HAVING", ctx.exception.hint)

    def test_error_nested_aggregate(self):
        with self.assertRaises(QueryError):
            q("SELECT SUM(COUNT(*)) FROM employees.csv")

    def test_error_sum_on_text(self):
        with self.assertRaises(QueryError) as ctx:
            q("SELECT SUM(name) FROM employees.csv")
        self.assertIn("SUM() expects numbers", ctx.exception.message)


# ---------------------------------------------------------------------------------------
# Engine: ORDER BY, LIMIT, DISTINCT
# ---------------------------------------------------------------------------------------


class TestOrderLimit(unittest.TestCase):
    def test_order_desc_limit(self):
        self.assertEqual(rows("SELECT name, salary FROM employees.csv ORDER BY salary DESC LIMIT 3"),
                         [("Eve Davis", 142000), ("Alice Johnson", 125000), ("Ivy Chen", 115000)])

    def test_order_multiple_keys_mixed_direction(self):
        res = rows("SELECT dept, name FROM employees.csv WHERE dept IN ('HR', 'Design') "
                   "ORDER BY dept DESC, name ASC")
        self.assertEqual(res, [("HR", "Mia Anderson"), ("HR", "Olivia Jackson"),
                               ("Design", "Grace Lee"), ("Design", "Karen Moore")])

    def test_order_by_column_not_selected(self):
        self.assertEqual(col("SELECT name FROM employees.csv ORDER BY age LIMIT 1"), ["Jack Taylor"])

    def test_order_by_alias_and_ordinal(self):
        a = col("SELECT salary * 2 AS double FROM employees.csv ORDER BY double DESC LIMIT 1")
        b = col("SELECT salary * 2 FROM employees.csv ORDER BY 1 DESC LIMIT 1")
        self.assertEqual(a, b)
        self.assertEqual(a, [284000])

    def test_order_by_expression(self):
        self.assertEqual(col("SELECT id FROM employees.csv ORDER BY salary + age * 1000 LIMIT 1"), [10])

    def test_nulls_last_asc_first_desc(self):
        asc = col("SELECT bonus FROM employees.csv ORDER BY bonus")
        self.assertEqual(asc[-3:], [None, None, None])
        self.assertEqual(asc[0], 2500)
        desc = col("SELECT bonus FROM employees.csv ORDER BY bonus DESC")
        self.assertEqual(desc[:3], [None, None, None])

    def test_order_is_stable(self):
        ids = col("SELECT id FROM employees.csv ORDER BY dept")
        self.assertEqual(ids[:2], [7, 11])  # Design, in file order

    def test_limit_offset(self):
        self.assertEqual(col("SELECT id FROM employees.csv ORDER BY id LIMIT 3 OFFSET 2"), [3, 4, 5])
        self.assertEqual(col("SELECT id FROM employees.csv LIMIT 0"), [])
        self.assertEqual(len(rows("SELECT id FROM employees.csv LIMIT 1000")), 16)

    def test_distinct(self):
        self.assertEqual(col("SELECT DISTINCT dept FROM employees.csv ORDER BY dept"),
                         ["Design", "Engineering", "HR", "Marketing", "Sales"])

    def test_order_by_position_out_of_range(self):
        with self.assertRaises(QueryError) as ctx:
            q("SELECT name FROM employees.csv ORDER BY 2")
        self.assertIn("out of range", ctx.exception.message)


# ---------------------------------------------------------------------------------------
# Query errors with carets
# ---------------------------------------------------------------------------------------


class TestQueryErrors(unittest.TestCase):
    def test_unknown_column_suggestion(self):
        with self.assertRaises(QueryError) as ctx:
            q("SELECT nme FROM employees.csv")
        err = ctx.exception
        self.assertEqual(err.message, "unknown column 'nme'")
        self.assertEqual(err.hint, "did you mean 'name'?")
        self.assertEqual(err.render().splitlines()[-2], "  |        ^^^")

    def test_double_quoted_string_hint(self):
        with self.assertRaises(QueryError) as ctx:
            q('SELECT * FROM employees.csv WHERE dept = "Sales"')
        self.assertIn("single quotes", ctx.exception.hint)

    def test_unknown_function(self):
        with self.assertRaises(QueryError) as ctx:
            q("SELECT FOO(name) FROM employees.csv")
        self.assertIn("unknown function FOO()", ctx.exception.message)

    def test_function_arity(self):
        with self.assertRaises(QueryError) as ctx:
            q("SELECT UPPER(name, dept) FROM employees.csv")
        self.assertIn("takes 1 argument", ctx.exception.message)

    def test_type_error_in_arithmetic(self):
        with self.assertRaises(QueryError) as ctx:
            q("SELECT name * 2 FROM employees.csv")
        self.assertIn("cannot apply '*'", ctx.exception.message)
        self.assertEqual(ctx.exception.pos, (1, 13))

    def test_select_star_without_from(self):
        with self.assertRaises(QueryError):
            q("SELECT *")

    def test_render_includes_source(self):
        with self.assertRaises(QueryError) as ctx:
            q("SELECT salary\nFROM employees.csv\nWHERE agee > 30")
        text = ctx.exception.render()
        self.assertEqual(text.splitlines(), [
            "query error: unknown column 'agee'",
            " --> line 3, column 7",
            "  |",
            "3 | WHERE agee > 30",
            "  |       ^^^^",
            "  = hint: did you mean 'age'?",
        ])


# ---------------------------------------------------------------------------------------
# Output formats
# ---------------------------------------------------------------------------------------


class TestFormatter(unittest.TestCase):
    def test_table(self):
        out = render_table(["name", "n"], [("ab", 5), (None, 12)])
        self.assertEqual(out, (
            "+------+----+\n"
            "| name | n  |\n"
            "+------+----+\n"
            "| ab   |  5 |\n"
            "| NULL | 12 |\n"
            "+------+----+\n"
            "(2 rows)\n"))

    def test_table_empty_and_single_row(self):
        self.assertTrue(render_table(["a"], []).endswith("(0 rows)\n"))
        self.assertTrue(render_table(["a"], [(1,)]).endswith("(1 row)\n"))

    def test_table_float_display(self):
        out = render_table(["x"], [(93333.33333333333,), (2.5,), (True,)])
        self.assertIn("93333.3333", out)
        self.assertIn("2.5", out)
        self.assertIn("true", out)

    def test_csv(self):
        out = render_csv(["a", "b"], [("x,y", None), (1.5, True)])
        self.assertEqual(out, 'a,b\n"x,y",\n1.5,true\n')

    def test_json(self):
        out = json.loads(render_json(["a", "a", "b"], [(1, 2, None)]))
        self.assertEqual(out, [{"a": 1, "a_2": 2, "b": None}])


# ---------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------


class TestCLI(unittest.TestCase):
    def run_main(self, *argv, **kw):
        out, err = io.StringIO(), io.StringIO()
        code = main(list(argv), stdin=kw.get("stdin"), stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def test_table_output(self):
        path = os.path.join(EXAMPLES, "employees.csv")
        code, out, _ = self.run_main("SELECT name FROM '%s' ORDER BY id LIMIT 2" % path)
        self.assertEqual(code, 0)
        self.assertIn("| Alice Johnson |", out)
        self.assertIn("(2 rows)", out)

    def test_json_output(self):
        code, out, _ = self.run_main("-f", "json", "SELECT a FROM stdin", stdin="a\n1\n")
        self.assertEqual(json.loads(out), [{"a": 1}])

    def test_csv_output(self):
        code, out, _ = self.run_main("--format", "csv", "SELECT a, a * 2 AS b FROM stdin", stdin="a\n1\n")
        self.assertEqual(out, "a,b\n1,2\n")

    def test_error_exit_code(self):
        code, out, err = self.run_main("SELECT # FROM t")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("syntax error: unexpected character '#'", err)
        self.assertIn("^", err)

    def test_missing_query(self):
        code, _, err = self.run_main()
        self.assertEqual(code, 2)

    def test_tokens_and_ast_flags(self):
        code, out, _ = self.run_main("--tokens", "SELECT a FROM t.csv")
        self.assertIn("PATH", out)
        code, out, _ = self.run_main("--ast", "SELECT a FROM t.csv WHERE a > 1")
        self.assertIn("BinaryOp >", out)

    def test_timing(self):
        code, _, err = self.run_main("--timing", "SELECT 1")
        self.assertIn("execute", err)

    def test_subprocess_file_query(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "tinyquery.py"),
             "SELECT dept, COUNT(*) AS n FROM examples/employees.csv GROUP BY dept ORDER BY n DESC LIMIT 1"],
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("| Engineering | 5 |", proc.stdout)

    def test_subprocess_stdin_pipe(self):
        with open(os.path.join(EXAMPLES, "employees.csv"), "rb") as fh:
            data = fh.read()
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "tinyquery.py"), "-f", "csv",
             "SELECT id FROM stdin LIMIT 3"],
            input=data, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.decode().replace("\r\n", "\n"), "id\n1\n2\n3\n")

    def test_subprocess_module_entry(self):
        proc = subprocess.run([sys.executable, "-m", "tinyquery", "--version"],
                              cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("tinyquery", proc.stdout)

    def test_file_relative_to_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "t.csv"), "w") as fh:
                fh.write("x\n1\n2\n")
            res = execute("SELECT SUM(x) FROM t.csv", base_dir=tmp)
            self.assertEqual(res.rows, [(3,)])


if __name__ == "__main__":
    unittest.main()
