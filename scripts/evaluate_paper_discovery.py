"""Evaluate title/abstract paper discovery without calling a model or vector service."""
import argparse
import json
from pathlib import Path
import os
import shutil
import statistics
import sys
import tempfile
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from literature_rag.application.paper_discovery import clear_discovery_cache, discovery_index_health, list_papers


def evaluate(library, cases):
    rows = []
    for case in cases:
        result = list_papers(library, case['query'], 0)
        ids = [row['document_id'] for row in result['documents']]
        expected = set(case.get('expected') or [])
        top5 = ids[:5]
        if expected:
            hit = bool(expected & set(top5))
            top1 = bool(ids and ids[0] in expected)
            precision = len(expected & set(top5)) / len(top5) if top5 else 0.0
            recall = len(expected & set(top5)) / len(expected)
        else:
            hit = not ids
            top1 = hit
            precision = 1.0 if not ids else 0.0
            recall = 1.0 if not ids else 0.0
        rows.append(dict(id=case['id'], query=case['query'], expected=sorted(expected), returned=ids,
                         top1=top1, hit_at_5=hit, precision_at_5=precision, recall_at_5=recall,
                         retrieval_method=result.get('retrieval_method')))
    denom = len(rows) or 1
    no_match = [r for r in rows if not r['expected']]
    return dict(version='paper-discovery-eval-v1', library=str(Path(library).resolve()), cases=rows,
                metrics=dict(top1_accuracy=sum(r['top1'] for r in rows) / denom,
                             recall_at_5=sum(r['recall_at_5'] for r in rows) / denom,
                             precision_at_5=sum(r['precision_at_5'] for r in rows) / denom,
                             no_match_rejection=sum(1 for r in no_match if r['hit_at_5']) / max(1, len(no_match))),
                index_health=discovery_index_health(library))


def _percentile(values, fraction):
    if not values:
        return None
    values = sorted(values)
    position = (len(values) - 1) * fraction
    lower, upper = int(position), min(int(position) + 1, len(values) - 1)
    return round(values[lower] + (values[upper] - values[lower]) * (position - lower), 3)


def _cold_index_build_ms(library):
    """Measure a first FTS build in a temporary metadata copy, leaving the active library untouched."""
    source = Path(library)
    with tempfile.TemporaryDirectory(prefix='paper-discovery-eval-') as name:
        target = Path(name)
        shutil.copy2(source / 'metadata.sqlite3', target / 'metadata.sqlite3')
        old_catalog = os.environ.get('FIBERSCOPE_PAPER_CATALOG')
        if old_catalog and Path(old_catalog).is_file():
            catalog = target / 'catalog.sqlite3'
            shutil.copy2(old_catalog, catalog)
            os.environ['FIBERSCOPE_PAPER_CATALOG'] = str(catalog)
        else:
            os.environ.pop('FIBERSCOPE_PAPER_CATALOG', None)
        try:
            clear_discovery_cache()
            started = perf_counter()
            list_papers(target, '', 0)
            return round((perf_counter() - started) * 1000, 3)
        finally:
            if old_catalog is None:
                os.environ.pop('FIBERSCOPE_PAPER_CATALOG', None)
            else:
                os.environ['FIBERSCOPE_PAPER_CATALOG'] = old_catalog
            clear_discovery_cache()


def benchmark(library, cases, repeats=3):
    queries = [case['query'] for case in cases]
    samples = []
    for _ in range(max(1, repeats)):
        for query in queries:
            started = perf_counter()
            list_papers(library, query, 0)
            samples.append((perf_counter() - started) * 1000)
    started = perf_counter()
    health = discovery_index_health(library)
    health_ms = (perf_counter() - started) * 1000
    return dict(samples=len(samples), repeats=repeats,
                query_p50_ms=_percentile(samples, .50), query_p95_ms=_percentile(samples, .95),
                query_min_ms=round(min(samples), 3), query_max_ms=round(max(samples), 3),
                health_check_ms=round(health_ms, 3), cold_index_build_ms=_cold_index_build_ms(library),
                index_health=health)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--library', type=Path, required=True)
    parser.add_argument('--cases', type=Path, default=ROOT / 'data/agent-evaluation/paper-discovery-v1/cases.json')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--repeats', type=int, default=3, help='Benchmark repetitions per case')
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text('utf-8'))['cases']
    result = evaluate(args.library, cases)
    result['performance'] = benchmark(args.library, cases, max(1, args.repeats))
    output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + '\n', encoding='utf-8')
    print(output)


if __name__ == '__main__':
    main()
