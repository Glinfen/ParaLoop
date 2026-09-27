"""Generate an offline diagnostic report; never invokes a provider or modifies source evidence."""

from __future__ import annotations

import argparse
from pathlib import Path

from patchloop.evaluation.evidence import write_failure_evidence


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    write_failure_evidence(args.task, args.trace, args.output)
    print(args.output)


if __name__ == "__main__":
    main()
