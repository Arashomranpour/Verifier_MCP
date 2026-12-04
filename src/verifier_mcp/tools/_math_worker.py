"""Child process for verify_math: reads JSON [expression, claimed_result] lines on stdin,
writes one JSON result line per request on stdout."""

from __future__ import annotations

import json
import sys

from verifier_mcp.tools.math_tools import _verify_math


def main() -> None:
    for line in sys.stdin:
        try:
            expression, claimed = json.loads(line)
            result = _verify_math(expression, claimed)
        except Exception as exc:  # noqa: BLE001
            result = {"verified": False, "error": f"{type(exc).__name__}: {exc}"}
        sys.stdout.write(json.dumps(result, default=str) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
