"""Compatibility shim: implementation moved to backend/eval_runtime/report_regression_baseline_20261106.py.

Kept so existing commands (`python scripts/report_regression_baseline_20261106.py ...`) and `import report_regression_baseline_20261106` from
other scripts keep working. Do not add logic here.
"""
import sys
from pathlib import Path

_BACKEND = str(Path(__file__).resolve().parents[1] / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

from eval_runtime import report_regression_baseline_20261106 as _impl  # noqa: E402

if __name__ == "__main__":
    _impl.main()
else:
    for _k, _v in vars(_impl).items():
        if _k not in {"__name__", "__loader__", "__package__", "__spec__", "__file__", "__cached__"}:
            globals()[_k] = _v
    sys.modules[__name__] = _impl
