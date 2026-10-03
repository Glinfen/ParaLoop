"""Freeze pending runtime repair material after E0, without model calls."""

from __future__ import annotations

import argparse
from pathlib import Path

from patchloop.evaluation.retrieval_runtime_repair import (
    freeze,
    freeze_diagnostic,
    freeze_recovery,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--e0-report", type=Path, required=True)
    parser.add_argument("--recovery-v5", action="store_true")
    parser.add_argument("--diagnostic-v6", action="store_true")
    args = parser.parse_args()
    if args.recovery_v5 and args.diagnostic_v6:
        parser.error("select only one revision")
    freezer = (
        freeze_diagnostic if args.diagnostic_v6 else freeze_recovery if args.recovery_v5 else freeze
    )
    print(freezer(args.root.resolve(strict=True), args.e0_report.resolve(strict=True)))


if __name__ == "__main__":
    main()
