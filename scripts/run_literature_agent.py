"""Compatibility shim: implementation moved to backend/agent_runner.py.

Kept so existing commands (`python scripts/run_literature_agent.py ...`) and `import run_literature_agent` from
other scripts keep working. Do not add logic here.
"""
import sys
from pathlib import Path

_BACKEND = str(Path(__file__).resolve().parents[1] / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

import agent_runner as _impl  # noqa: E402

if __name__ == "__main__":
    _impl.main()
else:
    for _k, _v in vars(_impl).items():
        if _k not in {"__name__", "__loader__", "__package__", "__spec__", "__file__", "__cached__"}:
            globals()[_k] = _v
    sys.modules[__name__] = _impl
