#!/usr/bin/env python3
"""Fail CI if any module of the integration has less than 95 % test coverage.

pytest's --cov-fail-under only checks the total, which a well-covered big
module can lift over a barely tested small one. The quality scale's
test-coverage rule asks for 95 % per module.

Usage: python3 tests/check_coverage.py coverage.json
(the JSON report of `pytest --cov-report=json:coverage.json`).
"""
from __future__ import annotations

import json
import pathlib
import sys

MINIMUM = 95.0


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    report = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
    files: dict[str, dict] = report["files"]
    if not files:
        print("The coverage report lists no files.")
        return 1

    failed = False
    width = max(len(name) for name in files)
    for name, data in sorted(files.items()):
        percent = data["summary"]["percent_covered"]
        mark = "" if percent >= MINIMUM else f"  < {MINIMUM:.0f} %"
        failed |= percent < MINIMUM
        print(f"{name:<{width}}  {percent:6.2f} %{mark}")
    total = report["totals"]["percent_covered"]
    print(f"{'Total':<{width}}  {total:6.2f} %")
    if failed:
        print(f"At least one module is below {MINIMUM:.0f} %.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
