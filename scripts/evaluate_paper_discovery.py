"""Evaluate title/abstract paper discovery without calling a model or vector service."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from literature_rag.application.paper_discovery import discovery_index_health, list_papers


def evaluate(library, cases, *, catalog_path=None):
    rows = []
    for case in cases:
        result = list_papers(library, case['query'], 0, catalog_path=catalog_path)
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
            top1 = None
            precision = None
            recall = None
        rows.append(dict(id=case['id'], query=case['query'], expected=sorted(expected), returned=ids,
                         top1=top1, hit_at_5=hit, precision_at_5=precision, recall_at_5=recall,
                         selection=result.get('selection'), retrieval_method=result.get('retrieval_method')))
    positive = [r for r in rows if r['expected']]
    no_match = [r for r in rows if not r['expected']]
    return dict(
        version='paper-discovery-eval-v1',
        library=str(Path(library).resolve()),
        cases=rows,
        metrics=dict(
            positive_cases=len(positive),
            no_match_cases=len(no_match),
            top1_accuracy=(sum(1 for r in positive if r['top1']) / len(positive)) if positive else None,
            recall_at_5=(sum(r['recall_at_5'] for r in positive) / len(positive)) if positive else None,
            precision_at_5=(sum(r['precision_at_5'] for r in positive) / len(positive)) if positive else None,
            no_match_rejection=(sum(1 for r in no_match if r['hit_at_5']) / len(no_match)) if no_match else None,
        ),
        index_health=discovery_index_health(library, catalog_path=catalog_path),
    )


def _positive_int(raw):
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError('must be positive')
    return value


def main():
    if __package__:
        from .paper_discovery_benchmark import benchmark, synthetic_benchmark
    else:
        from paper_discovery_benchmark import benchmark, synthetic_benchmark

    parser = argparse.ArgumentParser()
    parser.add_argument('--library', type=Path)
    parser.add_argument('--catalog', type=Path)
    parser.add_argument('--cases', type=Path, default=ROOT / 'data/agent-evaluation/paper-discovery-v1/cases.json')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--repeats', type=_positive_int, default=3, help='Timed passes over warmed queries')
    parser.add_argument('--synthetic-sizes', type=_positive_int, nargs='+', metavar='N',
                        help='Also benchmark temporary synthetic libraries, e.g. 20 50 200 1000')
    args = parser.parse_args()
    if not args.library and not args.synthetic_sizes:
        parser.error('specify --library or --synthetic-sizes')
    result = {}
    if args.library:
        cases = json.loads(args.cases.read_text('utf-8'))['cases']
        result = evaluate(args.library, cases, catalog_path=args.catalog)
        result['performance'] = benchmark(args.library, [c['query'] for c in cases], args.repeats,
                                          catalog_path=args.catalog)
    if args.synthetic_sizes:
        result['synthetic'] = [synthetic_benchmark(n, args.repeats) for n in args.synthetic_sizes]
    output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + '\n', encoding='utf-8')
    print(output)


if __name__ == '__main__':
    main()