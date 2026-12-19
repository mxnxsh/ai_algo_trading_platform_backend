"""Generate validation reports from the command line.

    python scripts/validation_report.py status
    python scripts/validation_report.py daily 2027-01-04
    python scripts/validation_report.py final
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.core.clock import get_calendar  # noqa: E402
from app.database.session import init_db, session_factory  # noqa: E402
from app.validation.program import ValidationService  # noqa: E402


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    init_db()
    svc = ValidationService(session_factory(), get_calendar())
    cmd = sys.argv[1]
    if cmd == "status":
        out = svc.status()
    elif cmd == "daily":
        out = svc.daily_report(date.fromisoformat(sys.argv[2]))
    elif cmd == "final":
        out = svc.final_report()
    else:
        print(__doc__)
        return 2
    text = json.dumps(out, indent=2, default=str)
    path = ROOT / "data" / "exports" / f"validation_{cmd}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    print(text[:4000])
    print(f"\nwritten: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
