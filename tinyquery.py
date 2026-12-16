#!/usr/bin/env python3
"""tinyquery entry point: python tinyquery.py "SELECT * FROM examples/employees.csv" """

import sys

from tinyquery.cli import console_main

if __name__ == "__main__":
    sys.exit(console_main())
