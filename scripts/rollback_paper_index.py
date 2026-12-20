"""Show current web QA version or roll back exactly one verified publication."""
import argparse
from pathlib import Path
import sys

from fastapi import HTTPException
from filelock import Timeout

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.literature import LiteratureSettings
from app.paper_index import current, rollback


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect", help="Only roll back if this exact version is still active")
    args = parser.parse_args()
    config = LiteratureSettings()
    if not config.intake_enabled:
        parser.error("Literature intake disabled")
    try:
        version = current(config) if args.expect is None else rollback(config, args.expect)
    except Timeout:
        parser.error("Index build in progress")
    except (HTTPException, ValueError):
        parser.error("Check active version and previous snapshot before rollback")
    print(version or "baseline")


if __name__ == "__main__":
    main()
