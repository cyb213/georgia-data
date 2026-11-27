#!/usr/bin/env python3
"""georgia-data command line: Georgian rates, fuel, air, weather, holidays, inflation.

Run as `python3 -I ge.py <command>`. Isolated mode drops the script directory
from sys.path, so this file puts its own directory back before the import.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from georgia_data.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(script_path=os.path.abspath(__file__)))
