# -*- coding: utf-8 -*-
"""
导出部署用「原始尺度」线性系数（不依赖 sklearn 推理）。
对每个树种 × 每个目标：取 exp13 选出的 k* 指标，在全部该树种样本上重拟合 Ridge(alpha=1)，
把标准化系数换算回原始尺度：y = intercept_raw + sum(coef_raw_j * x_j)。
输出 deploy/model_coefficients.json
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
LOG = set(meta['log_targets'])
exp13 = pd.read_csv(os.path.join(ROOT, 'models', 'exp13', 'per_species_minimal.csv'))
nested = pd.read_csv(os.path.join(ROOT, 'models', 'exp14', 'nested_per_species.csv'))


def _require_finite(value, label):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"Non-finite value for {label}: {value!r}")
    return result


nested_map = {}
for _, r in nested.iterrows():
    key = (r['species'], r['target'])
    nested_map[key] = _require_finite(r['nested_r2'], f"nested_r2[{key!r}]")

OUTDIR = args.output_dir
os.makedirs(OUTDIR, exist_ok=True)

DEPLOY = {}
for sp, nm, sid in [(0, '针叶木', 'softwood'), (1, '阔叶木', 'hardwood')]:
    sub = df[df.species == sp].reset_index(drop=True)
    rng = {
        f: [
            round(_require_finite(sub[f].min(), f"{nm}/{f}/min"), 4),
            round(_require_finite(sub[f].max(), f"{nm}/{f}/max"), 4),
        ]
        for f in FIBER
    }
    DEPLOY[sid] = {
        'species_cn': nm,
        'n': int(len(sub)),
        'feature_ranges': rng,
        'targets': {},
    }
    for _, row in exp13[exp13.species == nm].iterrows():
        t = row['target']
        if (nm, t) not in nested_map:
            raise KeyError(f"Missing nested_r2 for ({nm!r}, {t!r}) in models/exp14/nested_per_species.csv")
        nested_r2 = _require_finite(nested_map[(nm, t)], f"{nm}/{t}/nested_r2")
        cv_r2_selected = _require_finite(row['k_star_r2'], f"{nm}/{t}/k_star_r2")
        feats = [s.strip() for s in str(row['k_star_feats']).split('+')]
        assert all(f in FIBER for f in feats), feats
        y = sub[t].astype(float).values
        yfit = np.log10(np.clip(y, 1e-3, None)) if t in LOG else y
        X = sub[feats].values.astype(float)
        pipe = make_pipeline(StandardScaler(), Ridge(alpha=1.0))
        pipe.fit(X, yfit)
        sc = pipe.named_steps['standardscaler']
        rd = pipe.named_steps['ridge']
        coef_raw = [
            _require_finite(c, f"{nm}/{t}/coef[{feat}]")
            for feat, c in zip(feats, rd.coef_ / sc.scale_)
        ]
        intercept_raw = _require_finite(
            rd.intercept_ - float(np.sum(rd.coef_ * sc.mean_ / sc.scale_)),
            f"{nm}/{t}/intercept",
        )
        DEPLOY[sid]['targets'][t] = {
            'features': feats,
            'coef': coef_raw,
            'intercept': intercept_raw,
            'log10': bool(t in LOG),
            'k': int(row['k_star']),
            'cv_r2_selected': round(cv_r2_selected, 3),   # 挑选后(乐观)
            'nested_r2': round(nested_r2, 3),             # 嵌套(诚实)
            'reliable': bool(nested_r2 >= 0.40),          # 诚实R²≥0.4才算可信
        }
        print(f"{nm} {t}: k={int(row['k_star'])} CV R²={cv_r2_selected:+.2f} | {feats}")

path = os.path.join(OUTDIR, 'model_coefficients.json')
with open(path, 'w', encoding='utf-8') as fh:
    json.dump(DEPLOY, fh, ensure_ascii=False, indent=2, allow_nan=False)
print('\n->', path)
