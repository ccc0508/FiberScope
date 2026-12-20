import json
import os
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import evaluate_paper_discovery
import paper_discovery_benchmark as bench


def test_synthetic_cli_measures_verified_temp_catalog(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('FIBERSCOPE_DISCOVERY_CACHE_DIR', str(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['evaluate_paper_discovery.py', '--synthetic-sizes', '20', '--repeats', '2'])
    evaluate_paper_discovery.main()
    result, = json.loads(capsys.readouterr().out)['synthetic']
    assert result['active_papers'] == result['indexed_papers'] == 20
    assert not result['index_stale'] and result['index_bytes'] > 0
    assert result['cold_index_build_ms'] > 0 and result['python_peak_bytes'] > 0
    assert result['samples'] == 2 * len(result['workload'])
    assert 0 <= result['query_p50_ms'] <= result['query_p95_ms']
    counts = {item['query']: item['matches'] for item in result['workload']}
    assert counts['paper'] == 20 and counts['refining'] == 2
    assert counts['10.1000/test0'] == counts['S0X1'] == 1
    assert counts['graphene'] == 0
    assert os.environ['FIBERSCOPE_DISCOVERY_CACHE_DIR'] == str(tmp_path)
    assert not list(tmp_path.iterdir())


def test_build_failure_is_not_timed_as_success(monkeypatch):
    def unavailable(*args, **kwargs):
        return dict(stale=True, error_code='fts5_unavailable', active_papers=0, indexed_papers=0)

    monkeypatch.setattr(bench, 'discovery_index_health', unavailable)
    result = bench.benchmark('.', [], 1)
    assert result['cold_index_build_ms'] is result['index_bytes'] is None
    assert result['build_error'] == 'fts5_unavailable'


def test_percentile_interpolates_independently_of_order():
    assert bench._percentile([20, 10], .95) == pytest.approx(19.5)
    assert bench._percentile([10], .5) == 10
    assert bench._percentile([], .5) is None


def test_evaluation_covers_verified_collection_and_ambiguous_queries():
    path = ROOT / 'data/agent-evaluation/paper-discovery-v1/cases.json'
    cases = json.loads(path.read_text('utf-8'))['cases']
    assert len({c['id'] for c in cases}) == len(cases)
    assert any(not c['expected'] for c in cases)
    assert any(len(c['expected']) > 1 for c in cases)
    identities = bench.paper_catalog.legacy_identities()
    assert {did for c in cases for did in c['expected']} == set(identities)
