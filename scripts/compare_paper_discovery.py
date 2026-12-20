"""Compare topic retrieval on matched evidence. Network access requires --live."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sys
import tempfile
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from literature_rag.application.paper_discovery import list_papers, _load_entries_with_signature
from literature_rag.config import PAPER_DISCOVERY_MIN_SCORE, PAPER_DISCOVERY_RELAXED_SCORE
from literature_rag.diagnostics import combined_usage

if __package__:
    from .paper_discovery_benchmark import _empty_cache, _percentile
else:
    from paper_discovery_benchmark import _empty_cache, _percentile

DEFAULT_CASES = ROOT / 'data/agent-evaluation/paper-discovery-v1'
MODES = ('lexical', 'semantic', 'hybrid')
VERSION = 'paper-discovery-comparison-v1'


def load_cases(folder=DEFAULT_CASES):
    base = json.loads((folder / 'cases.json').read_text('utf-8'))['cases']
    extra = json.loads((folder / 'comparison.json').read_text('utf-8'))
    identity = set(extra['base_identity_ids'])
    cases = [dict(c, group='identity' if c['id'] in identity else 'topic') for c in base] + extra['cases']
    if len({c['id'] for c in cases}) != len(cases) or not identity <= {c['id'] for c in base}:
        raise ValueError('Duplicate or unknown case IDs')
    if any(c['group'] not in ('identity', 'topic') or not isinstance(c['expected'], list) for c in cases):
        raise ValueError('Cases need an explicit group and relevance judgments')
    return cases


class ScoreTape:
    """Call the real lookup once per normalized query. Offline misses fail closed."""
    def __init__(self, lookup=None, records=None, *, config=None):
        config = config or {}
        self.threshold = config.get('threshold', PAPER_DISCOVERY_MIN_SCORE)
        # Older recordings contain only the scores above their original cutoff.
        self.relaxed_threshold = config.get('relaxed_threshold', self.threshold if 'threshold' in config
                                            else PAPER_DISCOVERY_RELAXED_SCORE)
        self.lookup = lookup
        self.records = {} if records is None else records
        self.calls = 0
        self.keys = []

    def __call__(self, query):
        key = sha256(query.encode()).hexdigest()
        self.keys.append(key)
        if key not in self.records:
            if self.lookup is None:
                raise LookupError('No recorded scores')
            self.calls += 1
            start = perf_counter()
            try:
                scores = self.lookup(query)
            except Exception as exc:
                # Never export raw provider errors or request payloads.
                result = dict(error=type(exc).__name__)
            else:
                result = dict(scores=scores)
            usage = (getattr(self.lookup, 'usage', None) or {}) if 'scores' in result else {}
            safe = {k: usage[k] for k in ('prompt_tokens', 'input_tokens', 'total_tokens')
                    if type(usage.get(k)) is int and usage[k] >= 0}
            self.records[key] = dict(result, usage=safe or None, source=getattr(self.lookup, 'source', None),
                                     duration_ms=round((perf_counter() - start) * 1000, 3))
        record = self.records[key]
        if 'error' in record:
            raise LookupError('Recorded embedding lookup unavailable')
        return record['scores']


def _run(library, catalog, case, mode, tape):
    filters = {k: case[k] for k in ('authors', 'year', 'doi') if k in case}
    tape.keys.clear()
    start = perf_counter()
    result = list_papers(library, case['query'], 0, catalog_path=catalog,
                         semantic_lookup=None if mode == 'lexical' else tape, mode=mode, **filters)
    elapsed = round((perf_counter() - start) * 1000, 3)
    ids = [doc['document_id'] for doc in result['documents'][:5]]
    expected = set(case['expected'])
    hits = len(expected.intersection(ids))
    rr = next((1 / n for n, did in enumerate(ids, 1) if did in expected), 0)
    return dict(returned=ids, precision_at_5=hits / max(len(ids), 1) if expected else None,
                recall_at_5=hits / len(expected) if expected else None, rr_at_5=rr if expected else None,
                elapsed_ms=elapsed, semantic_status=result['semantic_status'], lookup_keys=tape.keys.copy(),
                retrieval_method=result['retrieval_method'], selection=result['selection']['status'],
                fallback=result.get('fallback'))


def metrics(rows):
    positive = [r for r in rows if r['rr_at_5'] is not None]
    negative = [r for r in rows if r['rr_at_5'] is None]

    def mean(key):
        return sum(r[key] for r in positive) / len(positive) if positive else None

    times = [r['elapsed_ms'] for r in rows]
    return dict(n=len(rows), positives=len(positive), negatives=len(negative),
                top1_accuracy=sum(r['rr_at_5'] == 1 for r in positive) / len(positive) if positive else None,
                mrr_at_5=mean('rr_at_5'), precision_at_5=mean('precision_at_5'), recall_at_5=mean('recall_at_5'),
                rejection=sum(not r['returned'] for r in negative) / len(negative) if negative else None,
                p50_ms=_percentile(times, .5), p95_ms=_percentile(times, .95),
                semantic_lookups=sum(len(r['lookup_keys']) for r in rows))


def compare(library, cases, catalog=None, *, lookup=None, replay=None, config=None):
    if lookup is not None and replay is not None:
        raise ValueError('Cannot use a live provider during replay')
    entries, signature = _load_entries_with_signature(library, catalog, with_abstracts=True)
    ids = {e['document_id'] for e in entries}
    if not ids or any(not set(case['expected']) <= ids for case in cases):
        raise ValueError('Target library is empty or missing relevant papers')
    context = dict(version=VERSION, directory=signature,
                   cases_hash=sha256(json.dumps(cases, sort_keys=True).encode()).hexdigest())
    if replay is not None and replay.get('context') != context:
        raise ValueError('Recording does not match this paper directory and case set')
    config = (replay or {}).get('config', config)
    tape = ScoreTape(lookup, replay['records'] if replay is not None else None, config=config)
    source = 'live' if lookup is not None else 'replay' if replay is not None else 'local'
    # Warm FTS before either baseline or paired measurement.
    list_papers(library, 'warmup', 0, catalog_path=catalog, mode='lexical')
    # Live collection uses actual routing. Both measured modes subsequently
    # replay the same score map, with supplier latency accounted for separately.
    if source == 'live':
        for case in cases:
            if case['group'] == 'topic':
                _run(library, catalog, case, 'hybrid', tape)
        tape.lookup = None
    rows = []
    for case in cases:
        modes = MODES if case['group'] == 'topic' and source != 'local' else ('lexical',)
        results = {m: _run(library, catalog, case, m, tape) for m in modes}
        rows.append(dict(case=case, results=results))

    topics = [r for r in rows if r['case']['group'] == 'topic']
    paired = [r for r in topics if source != 'local' and
              all(r['results'][m]['semantic_status'] == 'completed' for m in ('semantic', 'hybrid'))]
    records = list(tape.records.values())
    times = [r['duration_ms'] for r in records]
    return dict(context=context, source=source, cases=rows, config=config,
                identity=metrics([r['results']['lexical'] for r in rows if r['case']['group'] == 'identity']),
                lexical_topics=metrics([r['results']['lexical'] for r in topics]),
                paired_topics={m: metrics([r['results'][m] for r in paired]) for m in MODES},
                excluded_topics=[r['case']['id'] for r in topics if r not in paired],
                vector=dict(calls=tape.calls, recorded_queries=len(records),
                            failed=sum('error' in r for r in records),
                            usage=combined_usage(records), p50_ms=_percentile(times, .5),
                            p95_ms=_percentile(times, .95)), records=tape.records)

@contextmanager
def live_lookup(library):
    # Chroma can write on open. Never open the active collection in this process.
    from literature_worker import DirectoryVectorSearch, LiteratureRuntime

    with tempfile.TemporaryDirectory(prefix='discovery-copy-', ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        for resource in ('metadata.sqlite3', 'paper-vectors.json', 'structure.json'):
            if (library / resource).is_file():
                shutil.copy2(library / resource, root / resource)
        if (library / 'chroma').is_dir():
            shutil.copytree(library / 'chroma', root / 'chroma')
        runtime = LiteratureRuntime(root)
        try:
            settings = runtime.settings
            if not settings.embedding_api_key:
                raise ValueError('No embedding API key configured')
            yield DirectoryVectorSearch(runtime, 10), dict(
                provider=settings.embedding_provider, model=settings.embedding_model,
                dimensions=settings.embedding_dimensions, threshold=settings.paper_discovery_min_score,
                relaxed_threshold=settings.paper_discovery_relaxed_score, score_scope='raw_shortlist')
        finally:
            runtime.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--library', type=Path, required=True)
    parser.add_argument('--catalog', type=Path)
    parser.add_argument('--cases-dir', type=Path, default=DEFAULT_CASES)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--live', action='store_true', help='Allow paid query embeddings (must specify --record)')
    group.add_argument('--replay', type=Path)
    parser.add_argument('--record', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.live != bool(args.record):
        parser.error('--live and --record must be passed together')
    if args.record and args.record.exists():
        parser.error('Refusing to overwrite previous recording')
    if any(p and p.resolve() == args.output.resolve() for p in (args.replay, args.record)):
        parser.error('Output and recording must have different paths')
    cases = load_cases(args.cases_dir)
    with _empty_cache():
        if args.live:
            with live_lookup(args.library) as (lookup, config):
                report = compare(args.library, cases, args.catalog, lookup=lookup, config=config)
            args.record.parent.mkdir(parents=True, exist_ok=True)
            with args.record.open('x', encoding='utf-8') as out:
                json.dump({k: report[k] for k in ('context', 'config', 'records')}, out, indent=2)
        else:
            replay = json.loads(args.replay.read_text('utf-8')) if args.replay else None
            report = compare(args.library, cases, args.catalog, replay=replay)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items() if k not in ('cases', 'records')}, indent=2))


if __name__ == '__main__':
    main()
