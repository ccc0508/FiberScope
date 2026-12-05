"""Real PostgreSQL integration tests against an explicitly selected test environment.

TEST_DB_ENV must point to the ignored app.env created by restore_drill.py.
No import, migration, or write to business data is performed by these tests.
"""
import os
from pathlib import Path

import psycopg
import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from pydantic import ValidationError
from psycopg import sql
from psycopg.rows import dict_row

from app.catalog import VIEWS
from app.main import Params, Settings, build_query, create_app


@pytest.fixture(scope='module')
def settings():
    path = os.environ.get('TEST_DB_ENV')
    if not path:
        pytest.skip('Set TEST_DB_ENV to a restore-drill app.env for integration tests')
    assert Path(path).is_file()
    return Settings(_env_file=path)


@pytest.fixture(scope='module')
def client(settings):
    with TestClient(create_app(settings)) as value:
        yield value


@pytest.fixture
def database(settings):
    with psycopg.connect(host=settings.pghost, port=settings.pgport, dbname=settings.pgdatabase,
                         user=settings.pguser, password=settings.pgpassword, row_factory=dict_row) as conn:
        yield conn


def test_query_input_remains_a_parameter():
    payload = "x'; DROP TABLE fiber.sample; --"
    _, query, values = build_query('samples', Params(q=payload))
    assert payload not in query.as_string()
    assert values == [f'%{payload}%', f'%{payload}%']


def test_rejects_admin_application_account():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, pguser='postgres')


@pytest.mark.parametrize('endpoint', VIEWS)
def test_all_views_match_real_database(client, database, endpoint):
    spec = VIEWS[endpoint]
    response = client.get('/api/v1/'+endpoint, params={'page_size':500})
    assert response.status_code == 200, response.text
    body = response.json()
    expected = database.execute(sql.SQL('SELECT * FROM {} ORDER BY {}').format(
        sql.Identifier('fiber',spec.view), sql.SQL(', ').join(map(sql.Identifier,spec.order)))).fetchall()
    assert body['data'] == jsonable_encoder(expected)
    assert body['pagination']['total'] == spec.expected
    assert body['pagination']['total_pages'] == 1
    assert body['meta']['view'] == 'fiber.'+spec.view
    assert len(response.headers['X-Request-ID']) == 32


def test_health_and_metadata(client):
    response = client.get('/api/v1/health')
    assert response.status_code == 200
    assert response.json()['database'] == 'connected'
    assert response.json()['checked_at'].endswith('+00:00')
    response = client.get('/api/v1/metadata')
    assert response.status_code == 200
    metadata = response.json()
    assert metadata['counts']['samples'] == 61
    assert metadata['counts']['sources'] == 178
    assert metadata['counts']['quality'] == 4
    indicators = metadata['indicators']
    assert len([i for i in indicators if 'core' in i['scope']]) == 21
    assert len([i for i in indicators if 'recycled' in i['scope']]) == 25
    by_key = {i['key']:i for i in indicators}
    assert by_key['air_permeability']['unit_status'] == 'tentative'
    assert by_key['folding_endurance_raw']['unit'] is None
    assert by_key['folding_endurance_raw']['unit_status'] == 'unconfirmed'
    assert len(metadata['blocks']) == 14
    assert all(b['condition_label'] is None and b['metadata_status']=='unknown' for b in metadata['blocks'])
    assert next(b for b in metadata['blocks'] if b['block_code']=='G11')['raw_material_grade'] == '美废13#'
    assert 'canonical_code' in metadata['views']['samples']['columns']


def test_pagination_is_complete_and_stable(client):
    a = client.get('/api/v1/samples',params={'page_size':50}).json()
    b = client.get('/api/v1/samples',params={'page_size':50,'page':2}).json()
    all_rows = client.get('/api/v1/samples',params={'page_size':500}).json()['data']
    assert len(a['data']) == 50 and len(b['data']) == 11
    assert a['data']+b['data'] == all_rows
    assert a['pagination']['total_pages'] == 2
    empty = client.get('/api/v1/samples',params={'page':100}).json()
    assert empty['data'] == [] and empty['pagination']['total'] == 61


def test_filters_and_literal_search(client):
    for kind, expected in [('softwood',28),('hardwood',24),('blend',9)]:
        result = client.get('/api/v1/samples',params={'sample_type':kind}).json()
        assert result['pagination']['total'] == expected
        assert all(r['sample_type']==kind for r in result['data'])
    result = client.get('/api/v1/samples',params={'q':'sw_r14000'}).json()
    assert [r['canonical_code'] for r in result['data']] == ['SW_R14000']
    percent = client.get('/api/v1/samples',params={'q':'%'}).json()
    assert percent['pagination']['total'] == 9
    assert all('%' in r['display_name'] for r in percent['data'])
    for term in ["'; DROP TABLE fiber.sample; --",'没有这个样本']:
        response = client.get('/api/v1/samples',params={'q':term})
        assert response.status_code == 200
        assert response.json()['data'] == []
    response = client.get('/api/v1/beating',params={'material_code':'SW','min_revolutions':14000,'max_revolutions':14000})
    assert response.status_code == 200
    assert response.json()['data'][0]['canonical_code'] == 'SW_R14000'
    assert len(response.json()['data']) == 1
    result = client.get('/api/v1/recycled/cycles',params=[('block_code','G01'),('block_code','G11'),('cycle_no',1)]).json()
    assert {r['block_code'] for r in result['data']} == {'G01','G11'}
    assert all(r['cycle_no']==1 for r in result['data'])


def test_lineage_and_endpoint_reuse(client):
    rows = client.get('/api/v1/blends').json()['data']
    by_code = {r['display_code']:r for r in rows}
    assert by_code['zk010']['canonical_code'] == 'HW_R08000'
    assert by_code['zk100']['canonical_code'] == 'SW_R14000'
    assert all(r['sw_proportion_pct']+r['hw_proportion_pct']==100 for r in rows)
    result = client.get('/api/v1/lineage',params={'canonical_code':'SW_R14000','usage_type':'paper_measurement'}).json()
    assert result['pagination']['total'] == 1
    assert result['data'][0]['source_row'] > 0
    name = result['data'][0]['file_name']
    result = client.get('/api/v1/lineage',params={'file_name':name,'page_size':500}).json()
    assert all(r['file_name']==name for r in result['data'])


def test_nulls_and_quality_are_preserved(client):
    samples = client.get('/api/v1/samples',params={'canonical_code':'SW_R14000'}).json()['data']
    assert samples[0]['hw_beating_revolutions'] is None
    rows = client.get('/api/v1/quality').json()['data']
    assert [r['source_row'] for r in rows] == [5,6,13,60]
    assert rows[1]['length_distribution_sum_pct'] == 107.8
    assert rows[1]['deviation_from_100_pct'] == 7.8


@pytest.mark.parametrize('path,params',[
    ('samples',{'page':0}),('samples',{'page_size':501}),('samples',{'page':'abc'}),
    ('samples',{'sort':'canonical_code; DROP TABLE sample'}),('samples',{'sample_type':'other'}),
    ('samples',{'q':'x'*101}),('samples',{'material_code':'SW'}),('blends',{'sample_type':'blend'}),
    ('beating',{'min_revolutions':20,'max_revolutions':10}),('beating',{'material_code':'XX'}),
    ('recycled/cycles',{'block_code':'G99'}),('recycled/details',{'cycle_no':0}),
    ('lineage',{'usage_type':'made_up'}),
])
def test_invalid_queries_have_consistent_errors(client,path,params):
    response = client.get('/api/v1/'+path,params=params)
    assert response.status_code == 422, response.text
    error = response.json()['error']
    assert error['code'] == 'INVALID_QUERY'
    assert error['request_id'] == response.headers['X-Request-ID']


def test_app_cannot_read_base_tables_or_write(database):
    assert database.execute('SHOW default_transaction_read_only').fetchone()['default_transaction_read_only'] == 'on'
    assert database.execute("SELECT has_table_privilege(current_user, 'fiber.sample', 'SELECT') AS ok").fetchone()['ok'] is False
    assert database.execute("SELECT has_table_privilege(current_user, 'fiber.v_sample_overview', 'SELECT') AS ok").fetchone()['ok'] is True
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with database.transaction():
            database.execute('SELECT * FROM fiber.sample LIMIT 1')
    # Privilege lookup proves write denial without attempting a business-data mutation.
    for spec in VIEWS.values():
        assert database.execute('SELECT has_table_privilege(current_user,%s,%s) AS ok',
            ('fiber.'+spec.view,'INSERT,UPDATE,DELETE,TRUNCATE')).fetchone()['ok'] is False


def test_cors_and_methods(client, settings):
    allowed_origin = settings.cors_origins[0]
    response = client.get('/api/v1/health',headers={'Origin':allowed_origin})
    assert response.headers['access-control-allow-origin'] == allowed_origin
    response = client.get('/api/v1/health',headers={'Origin':'https://untrusted.example'})
    assert 'access-control-allow-origin' not in response.headers
    response = client.post('/api/v1/samples',json={})
    assert response.status_code == 405
    assert response.json()['error']['request_id'] == response.headers['X-Request-ID']
    assert client.get('/api/v1/missing').status_code == 404


def test_database_outage_does_not_leak_credentials():
    config = Settings(_env_file=None,pghost='127.0.0.1',pgport=1,pgpassword='test-secret-not-real')
    with TestClient(create_app(config)) as client:
        response = client.get('/api/v1/health')
    assert response.status_code == 503
    assert response.json()['error']['code'] == 'DATABASE_UNAVAILABLE'
    assert 'test-secret-not-real' not in response.text
    assert '127.0.0.1' not in response.text


def test_unexpected_error_has_request_id(settings):
    app = create_app(settings)

    @app.get('/test-only-error')
    def crash():
        raise RuntimeError('private implementation detail')

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get('/test-only-error')
    assert response.status_code == 500
    assert response.json()['error']['code'] == 'INTERNAL_ERROR'
    assert response.json()['error']['request_id'] == response.headers['X-Request-ID']
    assert 'private implementation detail' not in response.text


@pytest.mark.parametrize('field', ['canonical_code', 'q', 'file_name'])
def test_params_reject_nul_bytes_with_sanitized_validation_hints(field):
    app = create_app(Settings(_env_file=None))
    with TestClient(app) as client:
        response = client.get('/api/v1/samples', params={field: 'secret\x00payload'})
    assert response.status_code == 422
    error = response.json()['error']
    assert error['code'] == 'INVALID_QUERY'
    assert error['request_id'] == response.headers['X-Request-ID']
    assert 'secret' not in response.text and '\x00' not in response.text
    assert field in error['message']
    assert any(item.get('field') == field for item in error.get('details', []))


def test_validation_error_exposes_sanitized_field_hints_without_echoing_input():
    app = create_app(Settings(_env_file=None))
    with TestClient(app) as client:
        response = client.get('/api/v1/samples', params={'page': 0, 'evil_param': 'DROP TABLE'})
    assert response.status_code == 422
    error = response.json()['error']
    assert error['code'] == 'INVALID_QUERY'
    assert error['request_id'] == response.headers['X-Request-ID']
    assert 'DROP TABLE' not in response.text
    fields = {item.get('field') for item in error.get('details', [])}
    assert {'page', 'evil_param'} <= fields


def test_psycopg_data_error_maps_to_422_invalid_query():
    app = create_app(Settings(_env_file=None))

    @app.get('/test-only-data-error')
    def bad_data():
        raise psycopg.DataError('invalid input syntax for type integer: secret-detail')

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get('/test-only-data-error')
    assert response.status_code == 422
    error = response.json()['error']
    assert error['code'] == 'INVALID_QUERY'
    assert error['request_id'] == response.headers['X-Request-ID']
    assert 'secret-detail' not in response.text


def test_http_error_preserves_custom_and_standard_headers():
    from fastapi import HTTPException

    app = create_app(Settings(_env_file=None))

    @app.get('/test-only-401')
    def unauthorized():
        raise HTTPException(401, '需要令牌', headers={'WWW-Authenticate': 'Bearer'})

    @app.get('/test-only-429')
    def rate_limited():
        raise HTTPException(429, '请求过于频繁', headers={'Retry-After': '42'})

    with TestClient(app) as client:
        r405 = client.post('/api/v1/samples', json={})
        assert r405.status_code == 405
        assert 'GET' in r405.headers.get('allow', '')
        assert r405.json()['error']['request_id'] == r405.headers['X-Request-ID']

        r401 = client.get('/test-only-401')
        assert r401.status_code == 401
        assert r401.headers.get('www-authenticate') == 'Bearer'
        assert r401.json()['error']['request_id'] == r401.headers['X-Request-ID']

        r429 = client.get('/test-only-429')
        assert r429.status_code == 429
        assert r429.headers.get('retry-after') == '42'
        assert r429.json()['error']['request_id'] == r429.headers['X-Request-ID']


def test_database_and_unexpected_errors_log_request_id_and_stack(caplog):
    import logging

    app = create_app(Settings(_env_file=None))

    @app.get('/test-only-db-error')
    def db_down():
        raise psycopg.OperationalError('db-internal-secret')

    @app.get('/test-only-crash')
    def boom():
        raise RuntimeError('crash-internal-secret')

    with caplog.at_level(logging.ERROR, logger='app.main'):
        with TestClient(app, raise_server_exceptions=False) as client:
            r503 = client.get('/test-only-db-error')
            r500 = client.get('/test-only-crash')

    assert r503.status_code == 503
    assert 'db-internal-secret' not in r503.text
    rid_503 = r503.json()['error']['request_id']
    assert r500.status_code == 500
    assert 'crash-internal-secret' not in r500.text
    rid_500 = r500.json()['error']['request_id']

    by_rid = {getattr(rec, 'request_id', None): rec for rec in caplog.records}
    assert rid_503 in by_rid and by_rid[rid_503].exc_info is not None
    assert rid_500 in by_rid and by_rid[rid_500].exc_info is not None
    assert 'OperationalError' in caplog.text and 'RuntimeError' in caplog.text


# ---- Unit tests (no database): CORS policy, metadata batching/cache, pool sizing, sort keys ----

class _FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)

    def __iter__(self):
        return iter(self.rows)


class _FakeConnection:
    def __init__(self, log):
        self.log = log

    def execute(self, query, params=None):
        text = query if isinstance(query, str) else query.as_string()
        self.log.append((text, params))
        if 'information_schema.columns' in text:
            rows = []
            for view in params[1]:
                rows += [{'table_name': view, 'column_name': 'dataset_code'},
                         {'table_name': view, 'column_name': f'{view}_value'}]
            return _FakeResult(rows)
        if 'count(' in text:
            return _FakeResult([{'n': 7}])
        if 'block_code' in text:
            return _FakeResult([{'block_code': 'G01', 'block_name': '数据块01', 'block_order': 1,
                                 'raw_material_grade': None, 'condition_label': None, 'metadata_status': 'unknown'}])
        return _FakeResult([])


class _FakePool:
    instances = []

    def __init__(self, conninfo, *, kwargs, min_size, max_size, timeout, open):
        self.max_size = max_size
        self.log = []
        _FakePool.instances.append(self)

    def open(self):
        pass

    def close(self):
        pass

    def connection(self):
        from contextlib import contextmanager

        @contextmanager
        def manager():
            yield _FakeConnection(self.log)
        return manager()


@pytest.fixture
def fake_pool(monkeypatch):
    import app.main as main_module
    _FakePool.instances = []
    monkeypatch.setattr(main_module, 'ConnectionPool', _FakePool)
    return _FakePool


@pytest.mark.parametrize('origins', [['*'], ['http://localhost:5173', '*'], ['https://*.example.com'], ['  ']])
def test_cors_origins_reject_wildcards(origins):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, cors_origins=origins)


def test_cors_exposes_request_id_header(fake_pool):
    config = Settings(_env_file=None, cors_origins=['http://allowed.example'])
    with TestClient(create_app(config)) as client:
        response = client.get('/api/v1/missing', headers={'Origin': 'http://allowed.example'})
        assert response.headers['access-control-allow-origin'] == 'http://allowed.example'
        assert 'x-request-id' in response.headers['access-control-expose-headers'].lower()
        foreign = client.get('/api/v1/missing', headers={'Origin': 'https://evil.example'})
        assert 'access-control-allow-origin' not in foreign.headers


def test_connection_pool_max_size_is_ten(fake_pool):
    create_app(Settings(_env_file=None))
    assert fake_pool.instances[-1].max_size == 10


def test_metadata_batches_columns_in_one_snapshot_and_caches(fake_pool):
    app = create_app(Settings(_env_file=None))
    pool = fake_pool.instances[-1]
    with TestClient(app) as client:
        first = client.get('/api/v1/metadata')
        assert first.status_code == 200, first.text
        statements = [text for text, _ in pool.log]
        assert statements[0] == 'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'
        column_queries = [(t, p) for t, p in pool.log if 'information_schema.columns' in t]
        assert len(column_queries) == 1
        text, params = column_queries[0]
        assert 'ANY(%s)' in text and params[0] == 'fiber'
        assert sorted(params[1]) == sorted(s.view for s in VIEWS.values())
        body = first.json()
        for name, spec in VIEWS.items():
            assert body['views'][name]['columns'] == ['dataset_code', f'{spec.view}_value']
            assert body['views'][name]['sort'] == list(spec.order)
        assert body['counts']['samples'] == 7 and body['blocks'][0]['block_code'] == 'G01'
        calls = len(pool.log)
        second = client.get('/api/v1/metadata')
        assert second.json() == body
        assert len(pool.log) == calls  # served from the per-app cache


def test_metadata_cache_is_per_app_and_expires(fake_pool, monkeypatch):
    import app.main as main_module
    clock = [1000.0]
    monkeypatch.setattr(main_module.time, 'monotonic', lambda: clock[0])
    app_a = create_app(Settings(_env_file=None, metadata_cache_seconds=60))
    pool_a = fake_pool.instances[-1]
    app_b = create_app(Settings(_env_file=None, metadata_cache_seconds=60))
    pool_b = fake_pool.instances[-1]
    with TestClient(app_a) as a, TestClient(app_b) as b:
        a.get('/api/v1/metadata')
        b.get('/api/v1/metadata')
        assert pool_a.log and pool_b.log  # app B did not reuse app A's cache
        calls = len(pool_a.log)
        clock[0] += 59
        a.get('/api/v1/metadata')
        assert len(pool_a.log) == calls
        clock[0] += 2
        a.get('/api/v1/metadata')
        assert len(pool_a.log) > calls


def test_metadata_cache_disabled_with_zero_ttl(fake_pool):
    app = create_app(Settings(_env_file=None, metadata_cache_seconds=0))
    pool = fake_pool.instances[-1]
    with TestClient(app) as client:
        client.get('/api/v1/metadata')
        calls = len(pool.log)
        client.get('/api/v1/metadata')
        assert len(pool.log) == 2 * calls


def test_recycled_views_sort_by_dataset_first():
    assert VIEWS['recycled/cycles'].order == ('dataset_code', 'block_order', 'cycle_no')
    assert VIEWS['recycled/details'].order == ('dataset_code', 'block_order', 'cycle_no', 'replicate_no')
    assert VIEWS['quality'].order == ('dataset_code', 'source_row')
    _, query, _ = build_query('quality', Params())
    assert 'ORDER BY "dataset_code", "source_row"' in query.as_string()
