import json
from pathlib import Path

from scripts.compare_paper_discovery import ScoreTape, compare, load_cases


def test_comparison_replay_is_deterministic_and_reports_all_modes(tmp_path):
    root = Path('D:/develop/srp2.0/.rag-data/index-versions/paper-collection-chroma-v1')
    catalog = Path('D:/develop/srp2.0/.rag-data/paper-intake/catalog.sqlite3')
    cases = load_cases()
    lookup = lambda query: {'doc_cec3e2f8b5abaa89': .9}
    live = compare(root, cases, catalog, lookup=lookup, config={'test': True})
    recording = {k: live[k] for k in ('context', 'config', 'records')}
    replay = compare(root, cases, catalog, replay=recording)
    assert live['vector']['calls'] == replay['vector']['calls'] + 24
    assert live['paired_topics']['hybrid']['n'] == replay['paired_topics']['hybrid']['n']
    assert replay['vector']['calls'] == 0
    assert all(set(record) <= {'scores', 'usage', 'source', 'duration_ms'}
               for record in recording['records'].values())


def test_cases_have_unique_groups_and_relevance_lists():
    cases = load_cases()
    assert len({case['id'] for case in cases}) == len(cases)
    assert {'identity', 'topic'} <= {case['group'] for case in cases}
    assert all(isinstance(case['expected'], list) for case in cases)


def test_score_tape_does_not_export_provider_error_text():
    def broken(_):
        raise RuntimeError('secret provider response')
    tape = ScoreTape(broken)
    try:
        tape('topic')
    except LookupError:
        # A failed recording must be handled by the outer comparison as an excluded
        # topic, and it must not expose the exception text.
        pass
    assert 'secret' not in json.dumps(tape.records)
    assert next(iter(tape.records.values()))['error'] == 'RuntimeError'
