import json
import pytest

from literature_rag.application import paper_catalog
from scripts.compare_paper_discovery import ScoreTape, compare, load_cases


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setenv('FIBERSCOPE_DISCOVERY_CACHE_DIR', str(tmp_path / 'cache'))
    catalog = tmp_path / 'catalog.sqlite3'
    with paper_catalog.connect(tmp_path / 'metadata.sqlite3') as db:
        db.executescript("""
            CREATE TABLE documents(id TEXT PRIMARY KEY, filename TEXT, file_hash TEXT);
            CREATE TABLE chunks(document_id TEXT);
        """)
        for doc_id, paper in paper_catalog.legacy_identities().items():
            db.execute('INSERT INTO documents VALUES (?,?,?)',
                       (doc_id, f'{doc_id}.pdf', paper['pdf_sha256']))
            db.execute('INSERT INTO chunks VALUES (?)', (doc_id,))
    paper_catalog.initialize(catalog, tmp_path)
    return tmp_path, catalog


def test_comparison_replay_is_deterministic_and_reports_all_modes(library):
    root, catalog = library
    cases = load_cases()
    def lookup(query):
        return {'doc_cec3e2f8b5abaa89': .9}

    live = compare(root, cases, catalog, lookup=lookup, config={'test': True})
    recording = json.loads(json.dumps({k: live[k] for k in ('context', 'config', 'records')}))
    replay = compare(root, cases, catalog, replay=recording)
    assert live['vector']['calls'] == len(recording['records']) > 0
    assert not live['excluded_topics'] and not replay['excluded_topics']
    for mode in ('lexical', 'semantic', 'hybrid'):
        assert live['paired_topics'][mode]['n'] == sum(c['group'] == 'topic' for c in cases)
        for metric in ('top1_accuracy', 'mrr_at_5', 'recall_at_5', 'precision_at_5', 'rejection'):
            assert live['paired_topics'][mode][metric] == replay['paired_topics'][mode][metric]
    for first, second in zip(live['cases'], replay['cases'], strict=True):
        for mode, result in first['results'].items():
            assert result['returned'] == second['results'][mode]['returned']
    assert replay['vector']['calls'] == 0
    assert all(set(record) <= {'scores', 'usage', 'source', 'duration_ms'}
               for record in recording['records'].values())


def test_cases_have_unique_groups_and_relevance_lists():
    cases = load_cases()
    assert len({case['id'] for case in cases}) == len(cases)
    assert {'identity', 'topic'} <= {case['group'] for case in cases}
    assert all(isinstance(case['expected'], list) for case in cases)


def test_replay_uses_recorded_thresholds_without_changing_the_pure_vector_baseline(library):
    root, catalog = library
    doc = 'doc_cec3e2f8b5abaa89'
    cases = [dict(id='topic', group='topic', query='unmatchedword', expected=[doc])]
    live = compare(root, cases, catalog, lookup=lambda q: {doc: .48},
                   config={'threshold': .60, 'relaxed_threshold': .44})
    tape = {k: live[k] for k in ('context', 'config', 'records')}
    replay = compare(root, cases, catalog, replay=tape)
    results = replay['cases'][0]['results']
    assert live['vector']['calls'] == 1 and replay['vector']['calls'] == 0
    assert results['hybrid']['selection'] == 'low_confidence'
    assert results['hybrid']['returned'] == [doc]
    assert results['semantic']['returned'] == []
    tape['config']['relaxed_threshold'] = .50
    stricter = compare(root, cases, catalog, replay=tape)['cases'][0]['results']['hybrid']
    assert not stricter['returned'] and stricter['fallback']['scope'] == 'full_library'


def test_score_tape_does_not_export_provider_error_text():
    def broken(_):
        raise RuntimeError('secret provider response')
    tape = ScoreTape(broken)
    with pytest.raises(LookupError):
        tape('topic')
    with pytest.raises(LookupError):
        ScoreTape(records=tape.records)('topic')
    assert 'secret' not in json.dumps(tape.records)
    assert next(iter(tape.records.values()))['error'] == 'RuntimeError'
