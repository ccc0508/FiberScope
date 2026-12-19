"""Offline system regression suite. Use the same pytest assertions locally and in CI."""
import argparse
import json
import os
import platform
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
SUITE = "system-closure-v1"
MANIFEST = ROOT / "data/system-eval" / SUITE / "scenarios.json"


def run_metadata():
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                         stderr=subprocess.DEVNULL, timeout=3).decode("ascii").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        commit = None
    return dict(commit=commit, started_at=datetime.now(timezone.utc).isoformat(),
                environment=dict(runner="CI" if os.getenv("CI") else "local", os=platform.system(),
                                 arch=platform.machine(), python=platform.python_version()))


def load_scenarios():
    scenarios = json.loads(MANIFEST.read_text(encoding="utf-8"))
    ids, tests = set(), set()
    for case in scenarios:
        if not case["id"] or case["id"] in ids or not case["tests"]:
            raise ValueError(f"Invalid scenario {case['id']}")
        ids.add(case["id"])
        for test in case["tests"]:
            if test in tests or not test.startswith("test_") or ".py::test_" not in test:
                raise ValueError(f"Invalid or duplicate test {test}")
            tests.add(test)
    if not scenarios:
        raise ValueError("Empty system regression suite")
    return scenarios


def _test_key(nodeid):
    # A scenario includes every parameter combination of the named function.
    return nodeid.split("[", 1)[0].rsplit("/", 1)[-1]


class ClosureReport:
    def __init__(self, scenarios, path):
        self.scenarios = scenarios
        self.path = Path(path)
        self.run_id = uuid4().hex
        self.metadata = run_metadata()
        self.tests = {name for case in scenarios for name in case["tests"]}
        self.reports = defaultdict(dict)

    def pytest_collection_finish(self, session):
        for item in session.items:
            if _test_key(item.nodeid) in self.tests:
                self.reports[item.nodeid] = {}

    def pytest_runtest_logreport(self, report):
        if _test_key(report.nodeid) in self.tests:
            self.reports[report.nodeid][report.when] = report

    def result(self, case):
        failures, metrics = [], {}
        duration = 0.0
        for test in case["tests"]:
            selected = [node for node in self.reports if _test_key(node) == test]
            if not selected:
                failures.append(f"{test} not collected")
            for node in selected:
                phases = self.reports[node]
                duration += sum(r.duration for r in phases.values())
                for phase in ("setup", "call", "teardown"):
                    report = phases.get(phase)
                    if report is None or not report.passed:
                        outcome = report.outcome if report else "not run"
                        crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
                        # Preserve the assertion location without the traceback or its values.
                        location = f" ({Path(crash.path).name}:{crash.lineno})" if crash else ""
                        failures.append(f"{node} {phase} {outcome}{location}")
                        break
                # Only export explicit measurements, never tracebacks, prompts or fixture data.
                metrics[node] = dict(getattr(phases.get("call"), "user_properties", ())).get("closure", {})
        return dict(suite=SUITE, run_id=self.run_id, metadata=self.metadata,
                    scenario_id=case["id"], category=case["category"],
                    title=case["title"], status="failed" if failures else "passed",
                    duration_ms=round(duration * 1000, 2), test_count=len(metrics),
                    metrics=metrics, failures=failures)

    def pytest_sessionfinish(self, session, exitstatus):
        rows = [self.result(case) for case in self.scenarios]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        passed = sum(row["status"] == "passed" for row in rows)
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter:
            reporter.write_line(f"{SUITE}: {passed}/{len(rows)} passed. Report: {self.path}")
            for row in rows:
                for failure in row["failures"]:
                    reporter.write_line(f"{row['scenario_id']} {failure}")
        if passed != len(rows) and exitstatus == 0:
            import pytest
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_addoption(parser):
    parser.addoption("--closure-report", help="Write and enforce the system regression report")


def pytest_configure(config):
    path = config.getoption("--closure-report")
    if path:
        config.pluginmanager.register(ClosureReport(load_scenarios(), path))


def main():
    import pytest
    parser = argparse.ArgumentParser(description=__doc__)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    parser.add_argument("--output", type=Path, default=ROOT / "output" / SUITE / f"{stamp}.jsonl")
    cases = load_scenarios()
    parser.add_argument("--category", choices=sorted({case["category"] for case in cases}))
    args = parser.parse_args()
    selected = [case for case in cases if not args.category or case["category"] == args.category]
    # Pass the file path separately from the selector (Windows paths cannot contain '::').
    tests = [f"{ROOT / 'backend/tests'}/{name}" for case in selected for name in case["tests"]]
    return pytest.main(["-q", *tests], plugins=[ClosureReport(selected, args.output)])


if __name__ == "__main__":
    raise SystemExit(main())
