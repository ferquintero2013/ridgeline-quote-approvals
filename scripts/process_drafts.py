"""Process draft quotes end to end and write outputs/routing_results.json.

    python data/mock_stock_api.py          # terminal 1: the stock API mock
    python scripts/process_drafts.py       # terminal 2

Prices from the reporting export, checks stock through the API (with retries), routes
each quote, stores quotes, approval steps and the audit trail in SQLite, and writes the
results file. Nothing is written to SAP or to the reporting export.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import build_service  # noqa: E402
from app.pipeline import dumps_results  # noqa: E402
from app.settings import load_settings  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    settings = load_settings()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--drafts", type=Path, default=settings.drafts_path)
    parser.add_argument("--output", type=Path, default=settings.output_path)
    parser.add_argument("--fresh", action="store_true",
                        help=f"start from an empty local database ({settings.database_path.name})")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")

    if args.fresh and settings.database_path.exists():
        settings.database_path.unlink()

    service = build_service(settings)
    drafts = json.loads(args.drafts.read_text(encoding="utf-8"))["drafts"]
    results = service.process(drafts)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(dumps_results([r.to_output() for r in results]) + "\n", encoding="utf-8")

    print(f"{'draft':<10} {'status':<18} {'net':>10} {'disc%':>7} {'approver':<9} flags")
    for r in results:
        out = r.to_output()
        print(f"{out['draft_id']:<10} {out['status']:<18} {out['net_total']:>10} "
              f"{out['effective_discount_pct']:>7} {str(out['approver_id'] or '-'):<9} "
              f"{len(out['specialist_review_flags']) or (('dup of ' + out['duplicate_of']) if out['duplicate_of'] else '-')}")
    print(f"\nwrote {args.output}  |  evaluated as of {service.clock().isoformat()}"
          f"  |  rules {service.rules.get().version}  |  db {settings.database_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
