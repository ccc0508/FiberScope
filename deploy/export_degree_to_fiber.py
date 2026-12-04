# -*- coding: utf-8 -*-
"""
导出「打浆度 → 纤维」系数（分树种、二次 degree+degree²）。
y = b0 + b1*degree + b2*degree²  （原始尺度，推理不需 sklearn）
输出 deploy/degree_to_fiber_coefficients.json
"""
import argparse
import json
import math
import os
import sys
import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import make_pipeline
from sklearn.model_selection import KFold
from sklearn.metrics import r2_score
try: sys.stdout.reconfigure(encoding='utf-8')
except Exception: pass

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('training_root', help='Training project containing dataset/tabular and model experiment outputs')
parser.add_argument('output_dir', help='Destination directory for the exported coefficients')
args = parser.parse_args()
ROOT = args.training_root
df = pd.read_csv(os.path.join(ROOT, 'dataset', 'tabular', 'beating_clean.csv'))
with open(os.path.join(ROOT, 'dataset', 'tabular', 'meta.json'), encoding='utf-8') as fh:
    meta = json.load(fh)
FIBER = meta['fiber_names']
OUTDIR = args.output_dir
os.makedirs(OUTDIR, exist_ok=True)


def _require_finite(value, label):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"Non-finite value for {label}: {value!r}")
    return result


def cv_r2(X, y, repeats=3):
    X = np.asarray(X, float)
    y = np.asarray(y, float)
    s = []
    for r in range(repeats):
        kf = KFold(5, shuffle=True, random_state=42 + r)
        p = np.zeros_like(y)
        for tr, te in kf.split(X):
            m = make_pipeline(StandardScaler(), Ridge(alpha=1.0))
            m.fit(X[tr], y[tr])
            p[te] = m.predict(X[te]).ravel()
        s.append(r2_score(y, p))
    return float(np.mean(s))


DEPLOY = {}
for sp, nm, sid in [(0, '针叶木', 'softwood'), (1, '阔叶木', 'hardwood')]:
    sub = df[df.species == sp].reset_index(drop=True)
    d = sub['degree'].values.astype(float)
    d_min = _require_finite(d.min(), f"{nm}/degree_min")
    d_max = _require_finite(d.max(), f"{nm}/degree_max")
    X = np.column_stack([d, d ** 2])
    DEPLOY[sid] = {
        'species_cn': nm,
        'n': int(len(sub)),
        'degree_range': [round(d_min, 2), round(d_max, 2)],
        'fiber': {},
    }
    for f in FIBER:
        y = sub[f].values.astype(float)
        m = make_pipeline(StandardScaler(), Ridge(alpha=1.0))
        m.fit(X, y)
        sc = m.named_steps['standardscaler']
        rd = m.named_steps['ridge']
        # 原始尺度：c1=coef1/scale1, c2=coef2/scale2, b0=intercept - c1*mean1 - c2*mean2
        # 保留完整双精度浮点，避免 1e-6 数量级的二次项系数在 round(..., 6) 时截断归零或失真。
        c1 = _require_finite(rd.coef_[0] / sc.scale_[0], f"{nm}/{f}/coef_degree")
        c2 = _require_finite(rd.coef_[1] / sc.scale_[1], f"{nm}/{f}/coef_degree2")
        b0 = _require_finite(rd.intercept_ - c1 * sc.mean_[0] - c2 * sc.mean_[1], f"{nm}/{f}/intercept")
        r = _require_finite(cv_r2(X, y), f"{nm}/{f}/cv_r2")
        DEPLOY[sid]['fiber'][f] = {
            'intercept': b0,
            'coef_degree': c1,
            'coef_degree2': c2,
            'cv_r2': round(r, 3),
            'reliable': bool(r >= 0.40),
        }
        print(f"{nm} {f:<10} R²={r:+.2f} {'✅' if r>=0.4 else '❌'}")

path = os.path.join(OUTDIR, 'degree_to_fiber_coefficients.json')
with open(path, 'w', encoding='utf-8') as fh:
    json.dump(DEPLOY, fh, ensure_ascii=False, indent=2, allow_nan=False)
print('\n->', path)
