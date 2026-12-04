import pytest
from app.experiment_sql import validate_sql, execute
from literature_rag.application.tools import ToolTraceStore
from app.agent_answer import adapt_run

@pytest.mark.parametrize('query', [
    'SELECT canonical_code, tensile_index FROM fiber.v_fiber_paper_analysis WHERE sample_type=\'softwood\' ORDER BY tensile_index DESC LIMIT 5',
    'SELECT sample_type, COUNT(*), AVG(tensile_index) FROM fiber.v_fiber_paper_analysis GROUP BY sample_type',
    'SELECT * FROM fiber.v_sample_overview WHERE canonical_code IS NOT NULL',
])
def test_allowed_queries(query):
    normalized, view=validate_sql(query)
    assert normalized.startswith('SELECT') and all(v.startswith('v_') for v in view)

def test_known_unqualified_view_is_qualified():
    normalized,_=validate_sql('SELECT count(*) FROM v_sample_overview')
    assert 'fiber.v_sample_overview' in normalized

@pytest.mark.parametrize('query', [
    'DELETE FROM fiber.v_sample_overview',
    'SELECT * FROM fiber.v_sample_overview; SELECT 1',
    'SELECT * INTO copied FROM fiber.v_sample_overview',
    'SELECT * FROM pg_catalog.pg_authid',
    'SELECT pg_sleep(10) FROM fiber.v_sample_overview',
    "SELECT pg_read_file('/etc/passwd') FROM fiber.v_sample_overview",
    'SELECT public.myfunc() FROM fiber.v_sample_overview',
    'SELECT * FROM fiber.v_sample_overview FOR UPDATE',
    'WITH x AS (DELETE FROM fiber.sample RETURNING *) SELECT * FROM x',
    "SELECT 'x'::regclass FROM fiber.v_sample_overview",
    'SELECT * FROM fiber.v_sample_overview LIMIT -1',
    'SELECT * FROM fiber.v_sample_overview UNION SELECT * FROM pg_catalog.pg_authid',
])
def test_reject_queries(query):
    with pytest.raises(ValueError): validate_sql(query)

@pytest.mark.parametrize('query', [
    'SELECT a.sample_id FROM v_sample_overview a JOIN v_data_lineage b ON a.sample_id=b.sample_id',
    'SELECT a.sample_id FROM v_sample_overview a LEFT JOIN v_fiber_paper_analysis b USING(sample_id)',
    'SELECT * FROM v_sample_overview a CROSS JOIN v_sample_overview b',
    'SELECT * FROM v_sample_overview a FULL OUTER JOIN v_data_lineage b ON a.sample_id=b.sample_id',
    'SELECT * FROM v_fiber_paper_analysis WHERE tensile_index > (SELECT AVG(tensile_index) FROM v_fiber_paper_analysis)',
    'SELECT * FROM v_sample_overview s WHERE EXISTS (SELECT 1 FROM v_data_lineage l WHERE l.sample_id=s.sample_id)',
    'SELECT * FROM v_sample_overview WHERE sample_id IN (SELECT sample_id FROM v_data_lineage)',
    'SELECT * FROM (SELECT sample_id FROM v_sample_overview LIMIT 5) q',
    'SELECT (SELECT 1) FROM v_sample_overview',
    'SELECT * FROM v_sample_overview s JOIN LATERAL (SELECT sample_id FROM v_data_lineage l WHERE l.sample_id=s.sample_id LIMIT 1) q ON true',
])
def test_joins_and_subqueries(query):
    normalized, views=validate_sql(query)
    assert views and 'fiber.' in normalized

@pytest.mark.parametrize('query', [
    'SELECT * FROM v_sample_overview WHERE EXISTS (SELECT 1 FROM pg_catalog.pg_authid)',
    'SELECT (SELECT pg_read_file(\'/etc/passwd\')) FROM v_sample_overview',
    'SELECT * FROM (SELECT * FROM public.secret) q JOIN v_sample_overview s ON true',
    'SELECT * FROM v_sample_overview WHERE sample_id IN (SELECT sample_id FROM fiber.sample)',
    'SELECT * FROM v_sample_overview WHERE EXISTS (SELECT * INTO stolen FROM v_data_lineage)',
    'SELECT * FROM (SELECT * FROM v_sample_overview LIMIT -1) q',
    'SELECT * FROM (SELECT * FROM v_sample_overview FOR UPDATE) q',
    'SELECT * FROM v_sample_overview s JOIN LATERAL pg_ls_dir(\'/\') f ON true',
])
def test_nested_rejections(query):
    with pytest.raises(ValueError): validate_sql(query)

def test_all_views_are_recorded():
    _,views=validate_sql('SELECT * FROM v_sample_overview s JOIN v_data_lineage l USING(sample_id) WHERE EXISTS (SELECT 1 FROM v_fiber_paper_analysis f WHERE f.sample_id=s.sample_id)')
    assert views==['v_data_lineage','v_fiber_paper_analysis','v_sample_overview']


@pytest.mark.parametrize('query', [
    "SELECT CASE WHEN tensile_index IS NULL THEN 'missing' ELSE 'measured' END FROM v_fiber_paper_analysis",
    "SELECT CAST(tensile_index AS numeric(12, 3)), canonical_code::text FROM v_fiber_paper_analysis",
    "SELECT ROW_NUMBER() OVER w, LAG(sample_id) OVER w FROM v_sample_overview WINDOW w AS (ORDER BY sample_id)",
    "SELECT SUM(sample_id) OVER (ORDER BY sample_id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) FROM v_sample_overview",
    "SELECT sample_id FROM v_sample_overview UNION ALL SELECT sample_id FROM v_data_lineage ORDER BY sample_id LIMIT 5",
])
def test_expanded_read_only_syntax(query):
    normalized, views = validate_sql(query)
    assert views and 'fiber.' in normalized
    assert validate_sql(normalized) == (normalized, views)


def test_cte_references_are_not_qualified_and_physical_views_are_recorded():
    normalized, views = validate_sql(
        'WITH Samples AS (SELECT sample_id FROM v_sample_overview), '
        'ids AS (SELECT sample_id FROM SAMPLES UNION ALL SELECT sample_id FROM v_data_lineage) '
        'SELECT ROW_NUMBER() OVER (ORDER BY sample_id), sample_id FROM ids'
    )
    assert 'FROM samples' in normalized and 'FROM ids' in normalized
    assert views == ['v_data_lineage', 'v_sample_overview']


@pytest.mark.parametrize('query', [
    'WITH x AS (SELECT * FROM pg_catalog.pg_authid) SELECT * FROM v_sample_overview',
    'WITH x AS (SELECT * FROM v_sample_overview) SELECT * FROM public.x',
    'WITH x AS (SELECT * FROM v_sample_overview) SELECT * FROM x UNION ALL SELECT * FROM fiber.sample',
    'WITH x AS (SELECT * FROM v_sample_overview) SELECT * FROM x; SELECT * FROM v_data_lineage',
    'WITH RECURSIVE x AS (SELECT * FROM v_sample_overview) SELECT * FROM x',
    'SELECT sample_id FROM v_sample_overview UNION SELECT sample_id FROM v_sample_overview',
    'SELECT sample_id FROM v_sample_overview UNION ALL SELECT sample_id FROM v_data_lineage LIMIT 10001',
    "SELECT CASE WHEN sample_id > 0 THEN pg_sleep(1) END FROM v_sample_overview",
    'SELECT CAST(sample_id AS custom_type) FROM v_sample_overview',
    'SELECT array_agg(sample_id) OVER () FROM v_sample_overview',
])
def test_expanded_syntax_still_checks_types_relations_and_functions(query):
    with pytest.raises(ValueError):
        validate_sql(query)

def test_snapshot_and_display(tmp_path):
    store=ToolTraceStore(tmp_path/'trace.db')
    record=dict(run_id='test',call_id='call',status='completed',input={'tool':'query_experiment_data'},
        result={'view':'fiber.v_sample_overview','sql':'SELECT count(*) FROM fiber.v_sample_overview','rows':[[61]],'columns':['count']})
    store.complete(record)
    evidence=store.evidence('test')
    assert evidence[0]['kind']=='experiment_query'
    result=adapt_run({'status':'completed','answer':'61个样本[1]'},evidence,[],1)
    assert result['citations'][0]['kind']=='experiment_query'
    assert result['citations'][0]['document_id']==''

def test_rejected_query_never_connects(tmp_path,monkeypatch):
    monkeypatch.setattr('app.experiment_sql.connect',lambda:pytest.fail('must not connect'))
    result=execute(dict(tool='query_experiment_data',sql='DELETE FROM fiber.sample',reason='test'),'bad',ToolTraceStore(tmp_path/'t.db'))
    assert result['error_code']=='invalid_query'


def test_cte_aliases_self_joins_and_view_shadowing():
    normalized, views = validate_sql(
        'WITH a AS (SELECT sample_id FROM v_sample_overview) '
        'SELECT x.sample_id FROM a AS x'
    )
    assert views == ['v_sample_overview']
    assert 'fiber.v_sample_overview' in normalized
    assert 'fiber.a' not in normalized

    normalized_self, views_self = validate_sql(
        'WITH a AS (SELECT sample_id FROM v_sample_overview) '
        'SELECT a.sample_id, a2.sample_id FROM a JOIN a AS a2 ON a.sample_id = a2.sample_id'
    )
    assert views_self == ['v_sample_overview']
    assert 'fiber.a' not in normalized_self

    normalized_shadow, views_shadow = validate_sql(
        'WITH v_sample_overview AS (SELECT sample_id FROM v_data_lineage) '
        'SELECT x.sample_id FROM v_sample_overview AS x'
    )
    assert views_shadow == ['v_data_lineage']
    assert 'fiber.v_data_lineage' in normalized_shadow
    assert 'fiber.v_sample_overview' not in normalized_shadow
    assert 'FROM v_sample_overview AS x' in normalized_shadow

    normalized_both, views_both = validate_sql(
        'WITH v_sample_overview AS (SELECT sample_id FROM v_data_lineage) '
        'SELECT x.sample_id FROM v_sample_overview AS x '
        'JOIN fiber.v_sample_overview AS y ON x.sample_id = y.sample_id'
    )
    assert views_both == ['v_data_lineage', 'v_sample_overview']
    assert 'FROM v_sample_overview AS x' in normalized_both
    assert 'JOIN fiber.v_sample_overview AS y' in normalized_both

    with pytest.raises(ValueError):
        validate_sql('WITH a AS (SELECT sample_id FROM v_sample_overview) SELECT * FROM public.a AS x')


@pytest.mark.parametrize('query', [
    'SELECT * FROM ((SELECT sample_id FROM v_sample_overview) LIMIT 10001) q',
    'SELECT * FROM ((SELECT sample_id FROM v_sample_overview) LIMIT -1) q',
    'SELECT * FROM ((SELECT sample_id FROM v_sample_overview) OFFSET 10001) q',
    'SELECT * FROM ((SELECT sample_id FROM v_sample_overview) OFFSET -1) q',
    'SELECT * FROM ((SELECT sample_id FROM v_sample_overview) LIMIT (SELECT 5 FROM v_sample_overview)) q',
    'SELECT * FROM ((SELECT sample_id FROM v_sample_overview) OFFSET (SELECT 5 FROM v_sample_overview)) q',
])
def test_subquery_limit_and_offset_bypasses_are_rejected(query):
    with pytest.raises(ValueError):
        validate_sql(query)


def test_subquery_valid_limit_and_offset_allowed():
    normalized, views = validate_sql('SELECT * FROM ((SELECT sample_id FROM v_sample_overview) LIMIT 10 OFFSET 5) q')
    assert views == ['v_sample_overview']
    assert 'LIMIT 10' in normalized and 'OFFSET 5' in normalized


def test_char_length_and_dpipe_string_amplification_guards():
    normalized, views = validate_sql(
        "SELECT CAST(canonical_code AS VARCHAR(255)), CAST(canonical_code AS CHAR(1000)), "
        "CAST(canonical_code AS VARCHAR), CAST(tensile_index AS numeric(12, 3)), "
        "canonical_code || '-' || sample_type FROM v_fiber_paper_analysis"
    )
    assert views == ['v_fiber_paper_analysis'] and '||' in normalized

    for bad in [
        "SELECT CAST('x' AS CHAR(10000000)) FROM v_sample_overview",
        "SELECT CAST('x' AS CHAR(1001)) FROM v_sample_overview",
        "SELECT CAST('x' AS VARCHAR(1001)) FROM v_sample_overview",
        "SELECT CAST('x' AS CHAR(0)) FROM v_sample_overview",
        "SELECT CAST('x' AS VARCHAR(10, 2)) FROM v_sample_overview",
        "SELECT 'a' || 'b' || 'c' || 'd' || 'e' || 'f' || 'g' || 'h' || 'i' || 'j' FROM v_sample_overview",
        "SELECT ((((((((('a' || 'b') || 'c') || 'd') || 'e') || 'f') || 'g') || 'h') || 'i') || 'j') FROM v_sample_overview",
        (
            "WITH c0 AS (SELECT CAST('x' AS CHAR(1000)) AS s FROM v_sample_overview LIMIT 1), "
            + ', '.join(f'c{i} AS (SELECT s || s AS s FROM c{i - 1})' for i in range(1, 14))
            + ' SELECT s FROM c13'
        ),
    ]:
        with pytest.raises(ValueError):
            validate_sql(bad)

    import sqlglot
    with pytest.raises((ValueError, sqlglot.errors.SqlglotError)):
        validate_sql("SELECT CAST('x' AS VARCHAR(-1)) FROM v_sample_overview")


def test_execute_streams_rows_and_stops_immediately_on_char_budget(tmp_path, monkeypatch):
    from types import SimpleNamespace

    class StreamingCursor:
        def __init__(self, rows):
            self._rows = list(rows)
            self.fetch_calls = 0
            self.description = [SimpleNamespace(name='payload')]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, sql):
            self.sql = sql

        def fetchmany(self, *args, **kwargs):
            pytest.fail('execute() must stream with fetchone() instead of fetchmany()')

        def fetchone(self):
            self.fetch_calls += 1
            if self.fetch_calls <= len(self._rows):
                return self._rows[self.fetch_calls - 1]
            return None

    class StreamingDB:
        def __init__(self, rows):
            self.cur = StreamingCursor(rows)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, sql):
            if sql.startswith('EXPLAIN'):
                return SimpleNamespace(fetchone=lambda: ([{'Plan': {'Node Type': 'Seq Scan', 'Total Cost': 10, 'Plan Rows': 100}}],))
            return SimpleNamespace(fetchone=lambda: None)

        def cursor(self, *args, **kwargs):
            return self.cur

    monkeypatch.setattr('app.experiment_result_metadata.describe_outputs', lambda *args, **kwargs: [])

    # 100 rows of 10,000 chars each: must accept 2 rows (20k chars), abort on row 3, never fetch rows 4..100.
    db_budget = StreamingDB([('x' * 10000,) for _ in range(100)])
    monkeypatch.setattr('app.experiment_sql.connect', lambda: db_budget)
    res = execute(dict(tool='query_experiment_data', sql='SELECT canonical_code FROM v_sample_overview', reason='test'),
                  'run-budget', ToolTraceStore(tmp_path / 'budget.db'))
    assert res['status'] == 'completed'
    assert res['result']['truncated'] is True
    assert res['result']['row_count'] == 2
    assert res['result']['result_state'] == 'truncated'
    assert db_budget.cur.fetch_calls == 3

    # Single oversized row (>24,000 chars): must stop on row 1 and report truncated (not empty).
    db_huge = StreamingDB([('x' * 30000,) for _ in range(10)])
    monkeypatch.setattr('app.experiment_sql.connect', lambda: db_huge)
    res_huge = execute(dict(tool='query_experiment_data', sql='SELECT canonical_code FROM v_sample_overview', reason='test'),
                       'run-huge', ToolTraceStore(tmp_path / 'huge.db'))
    assert res_huge['status'] == 'completed'
    assert res_huge['result']['truncated'] is True
    assert res_huge['result']['row_count'] == 0
    assert res_huge['result']['result_state'] == 'truncated'
    assert '仅返回部分行' in res_huge['result']['result_notice']
    assert db_huge.cur.fetch_calls == 1

    # 101 small rows: must stop at 101 fetches and return 100 rows with truncated=True.
    db_rows = StreamingDB([(f'r{i}',) for i in range(150)])
    monkeypatch.setattr('app.experiment_sql.connect', lambda: db_rows)
    res_rows = execute(dict(tool='query_experiment_data', sql='SELECT canonical_code FROM v_sample_overview', reason='test'),
                       'run-rows', ToolTraceStore(tmp_path / 'rows.db'))
    assert res_rows['status'] == 'completed'
    assert res_rows['result']['truncated'] is True
    assert res_rows['result']['row_count'] == 100
    assert db_rows.cur.fetch_calls == 101
