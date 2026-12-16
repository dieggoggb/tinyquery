"""Reproducible benchmark: python bench/bench.py [rows]

Generates a synthetic CSV (default 100,000 rows x 6 columns) in a temp
directory and times end-to-end queries (load + infer + execute), best of 3.
"""

import os
import random
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tinyquery import execute  # noqa: E402

DEPTS = ["Engineering", "Sales", "Marketing", "Design", "HR", "Finance", "Support"]
CITIES = ["Austin", "Chicago", "New York", "San Francisco", "Seattle", "Boston", "Denver"]

QUERIES = [
    ("full scan", "SELECT * FROM data.csv"),
    ("filter", "SELECT name, salary FROM data.csv WHERE salary > 150000 AND remote"),
    ("LIKE", "SELECT COUNT(*) FROM data.csv WHERE name LIKE '%7%'"),
    ("GROUP BY + aggregates",
     "SELECT dept, COUNT(*), AVG(salary), MAX(age) FROM data.csv GROUP BY dept"),
    ("ORDER BY + LIMIT", "SELECT name, salary FROM data.csv ORDER BY salary DESC LIMIT 10"),
]


def generate(path, n):
    rnd = random.Random(42)
    with open(path, "w", newline="") as fh:
        fh.write("id,name,dept,city,salary,age,remote\n")
        for i in range(1, n + 1):
            fh.write("%d,user_%d,%s,%s,%d,%d,%s\n" % (
                i, i, rnd.choice(DEPTS), rnd.choice(CITIES),
                rnd.randint(40000, 200000), rnd.randint(21, 65),
                "true" if rnd.random() < 0.4 else "false"))


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 100000
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "data.csv")
        generate(path, n)
        size_mb = os.path.getsize(path) / 1e6
        print("tinyquery benchmark: %d rows, %.1f MB CSV, Python %s" % (
            n, size_mb, sys.version.split()[0]))
        print()
        print("| Query | Time (best of 3) | Rows/sec |")
        print("|---|---:|---:|")
        for label, sql in QUERIES:
            best = float("inf")
            for _ in range(3):
                t0 = time.perf_counter()
                execute(sql, base_dir=tmp)
                best = min(best, time.perf_counter() - t0)
            print("| %s | %.0f ms | %s |" % (label, best * 1000, format(int(n / best), ",")))


if __name__ == "__main__":
    main()
