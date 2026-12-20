"""Evaluate title/abstract paper discovery without calling a model or vector service."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from literature_rag.application.paper_discovery import discovery_index_health, list_papers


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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--library', type=Path, required=True)
    parser.add_argument('--cases', type=Path, default=ROOT / 'data/agent-evaluation/paper-discovery-v1/cases.json')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text('utf-8'))['cases']
    result = evaluate(args.library, cases)
    output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + '\n', encoding='utf-8')
    print(output)


if __name__ == '__main__':
    main()