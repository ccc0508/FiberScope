"""Compatibility shim: implementation moved to backend/eval_runtime/qa_judge_prompt_v2.py.

Kept so `import qa_judge_prompt_v2` from existing scripts keeps working. Do not add logic here.
"""
import sys
from pathlib import Path

_BACKEND = str(Path(__file__).resolve().parents[1] / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

from eval_runtime import qa_judge_prompt_v2 as _impl  # noqa: E402

for _k, _v in vars(_impl).items():
    if _k not in {"__name__", "__loader__", "__package__", "__spec__", "__file__", "__cached__"}:
        globals()[_k] = _v
sys.modules[__name__] = _impl
