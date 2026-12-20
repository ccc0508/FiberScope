"""Preview or retry retention for the configured web paper library."""
import argparse
from pathlib import Path
import sqlite3
import sys

from filelock import Timeout

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.literature import LiteratureSettings
from app.paper_index import prune


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Archive citations and remove eligible snapshots")
    args = parser.parse_args()
    config = LiteratureSettings()
    if not config.intake_enabled or not config.catalog_path.exists():
        parser.error("Enable literature intake and initialize the catalog first")
    try:
        results = prune(config, apply=args.apply)
    except Timeout:
        parser.error("Index maintenance in progress")
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            parser.error("Catalog schema is not initialized; start the backend once before pruning")
        raise
    for version, status in results.items():
        print(version, status)
    if "deferred" in results.values():
        raise SystemExit(1)


if __name__ == "__main__":
    main()
