"""Prediction contract and numerical regression against delivered CSV fixtures. No DB needed."""
import csv
from fastapi.testclient import TestClient
import pytest

from app.main import Settings, create_app
from app.prediction import FIBER_NAMES, MODEL_DIR, get_engine


@pytest.fixture(scope='module')
def client():
    # Do not start the database lifespan: the real prediction routes must work without it.
    return TestClient(create_app(Settings(_env_file=None)))


def rows(name):
    with (MODEL_DIR / name).open(encoding='utf-8-sig', newline='') as handle:
        return list(csv.DictReader(handle))


def example(species='softwood'):
    return dict(get_engine().examples[species])


def test_metadata_is_independent_of_database(client):
    response = client.get('/api/v1/prediction/metadata')
    assert response.status_code == 200
    assert response.headers['X-Request-ID']
    data = response.json()
    assert [s['sample_count'] for s in data['species']] == [28, 24]
    assert len(data['model_version']) == 16
    for model in data['species']:
        assert len(model['features']) == 12
        assert set(model['example']['features']) == {f['key'] for f in model['features']}
    assert any('整链' in note for note in data['notes'])


@pytest.mark.parametrize('source,expected', list(zip(rows('demo_input.csv'), rows('demo_output.csv'))))
def test_fiber_predictions_match_delivered_demo(client, source, expected):
    features = {key: float(source[name]) for name, key in FIBER_NAMES.items()}
    response = client.post('/api/v1/prediction/fiber', json={'species': source['species'], 'features': features})
    assert response.status_code == 200, response.text
    data = response.json()
    assert len(data['paper']) == 9 and data['fiber'] == []
    for item in data['paper']:
        assert item['value'] == pytest.approx(float(expected[item['name']]), rel=1e-10)
        if not item['model_reliable']:
            assert item['reference_only']
    assert data['input']['features'] == features


@pytest.mark.parametrize('source,expected', list(zip(rows('demo_chain_input.csv'), rows('demo_chain_output.csv'))))
def test_chain_predictions_match_delivered_demo_without_claiming_chain_accuracy(client, source, expected):
    response = client.post('/api/v1/prediction/degree', json={'species': source['species'], 'degree': float(source['degree'])})
    assert response.status_code == 200, response.text
    data = response.json()
    assert len(data['paper']) == 9 and len(data['fiber']) == 12
    for item in data['paper']:
        assert item['value'] == pytest.approx(float(expected['预测_' + item['name']]), abs=0.000051)
        assert item['reference_only']
    for item in data['fiber']:
        name = next(name for name, key in FIBER_NAMES.items() if key == item['key'])
        assert item['value'] == pytest.approx(float(expected['纤维_' + name]), abs=0.000051)
    assert any(item['unreliable_inputs'] for item in data['paper'])
    assert any('未经独立验证' in warning for warning in data['warnings'])


@pytest.mark.parametrize('species,canonical', [(0, 'softwood'), (1, 'hardwood'), ('0', 'softwood'),
                                             ('1.0', 'hardwood'), (' 针叶木 ', 'softwood'), ('阔叶木', 'hardwood')])
def test_species_aliases_work_in_both_routes(client, species, canonical):
    for endpoint, payload in [('degree', {'degree': 50}), ('fiber', {'features': example(canonical)})]:
        response = client.post('/api/v1/prediction/' + endpoint, json={'species': species, **payload})
        assert response.status_code == 200
        assert response.json()['species'] == canonical


@pytest.mark.parametrize('body', [
    {'species': 'blend', 'degree': 50}, {'species': True, 'degree': 50},
    {'species': 'softwood', 'degree': 0}, {'species': 'softwood', 'degree': -1},
    {'species': 'softwood', 'degree': 101}, {'species': 'softwood', 'degree': True},
    {'species': 'softwood', 'degree': '50'}, {'species': 'softwood'},
    {'species': 'softwood', 'degree': 50, 'unexpected': 1},
])
def test_invalid_degree_inputs_return_safe_422(client, body):
    response = client.post('/api/v1/prediction/degree', json=body)
    assert response.status_code == 422
    assert response.json()['error']['request_id']


@pytest.mark.parametrize('literal', ['NaN', 'Infinity', '-Infinity'])
def test_nonfinite_inputs_are_rejected(client, literal):
    response = client.post('/api/v1/prediction/degree', content='{"species":"softwood","degree":' + literal + '}',
                           headers={'Content-Type': 'application/json'})
    assert response.status_code == 422


def test_missing_and_unknown_features_report_useful_errors(client):
    response = client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': {}})
    assert response.status_code == 422
    assert '必需指标' in response.json()['error']['message']
    response = client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': {'typo': 1}})
    assert response.status_code == 422
    assert '无法识别' in response.json()['error']['message']


@pytest.mark.parametrize('value', [None, True, -1, 'invalid'])
def test_bad_feature_values_are_rejected(client, value):
    values = example()
    values['fiber_length_arithmetic_mm'] = value
    assert client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': values}).status_code == 422


def test_only_model_required_features_are_needed(client):
    required = get_engine().required_features('softwood')
    values = {key: value for key, value in example().items() if key in required}
    response = client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': values})
    assert response.status_code == 200


def test_percentage_units_are_checked(client):
    values = example()
    values['fines_length_pct'] = 101
    response = client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': values})
    assert response.status_code == 422
    assert '物理范围' in response.json()['error']['message']


def test_direct_extrapolation_downgrades_affected_paper_results(client):
    values = example()
    values['fiber_length_arithmetic_mm'] = 2
    data = client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': values}).json()
    assert any('训练范围' in warning for warning in data['warnings'])
    affected = [item for item in data['paper'] if not item['in_range']]
    assert affected and all(item['reference_only'] and item['notes'] for item in affected)


def test_chain_checks_both_stage_ranges(client):
    data = client.post('/api/v1/prediction/degree', json={'species': 'softwood', 'degree': 95}).json()
    assert any('打浆度' in warning and '外推' in warning for warning in data['warnings'])
    assert any('纤维指标超出' in warning for warning in data['warnings'])
    assert all(not item['in_range'] and item['reference_only'] for item in data['paper'])
    assert all(not item['in_range'] for item in data['fiber'])


def test_unconfirmed_units_are_not_silently_confirmed(client):
    data = client.post('/api/v1/prediction/degree', json={'species': 'softwood', 'degree': 50}).json()
    results = {item['key']: item for item in data['paper']}
    assert results['folding_endurance_raw']['unit'] is None
    assert results['air_permeability']['unit_status'] == 'tentative'


def test_overflow_returns_validation_error_not_server_error(client):
    values = example()
    values['fiber_length_arithmetic_mm'] = 1e308
    response = client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': values})
    assert response.status_code == 422


def test_missing_model_files_produce_service_error(client, monkeypatch):
    from app import prediction
    def missing():
        raise FileNotFoundError('private/path')
    monkeypatch.setattr(prediction, 'get_engine', missing)
    response = client.get('/api/v1/prediction/metadata')
    assert response.status_code == 503
    assert 'private/path' not in response.text


def test_unused_optional_features_do_not_trigger_extrapolation_warning(client):
    engine = get_engine()
    assert 'fines_area_pct' not in engine.required_features('softwood')
    values = example()
    low, high = engine.paper['softwood']['feature_ranges']['细小纤维面积比']
    values['fines_area_pct'] = min(100, high * 10)
    assert values['fines_area_pct'] > high
    data = client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': values}).json()
    assert not any('训练范围' in warning for warning in data['warnings'])
    baseline = client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': example()}).json()
    assert [(i['in_range'], i['status']) for i in data['paper']] == [(i['in_range'], i['status']) for i in baseline['paper']]
    # A consumed feature outside its range is still reported.
    values['fiber_length_arithmetic_mm'] = 2
    data = client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': values}).json()
    warning = next(w for w in data['warnings'] if '训练范围' in w)
    assert '面积' not in warning


def test_log10_overflow_marks_only_that_target_unavailable(client):
    values = example()
    # 透气度 is a log10 target: 10 ** (3.63 * 100 - ...) overflows while linear targets stay finite.
    values['fiber_length_arithmetic_mm'] = 100
    response = client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': values})
    assert response.status_code == 200, response.text
    data = response.json()
    results = {item['name']: item for item in data['paper']}
    broken = results['透气度']
    assert broken['value'] is None and broken['available'] is False
    assert broken['status'] == '不可用' and broken['reference_only']
    assert any('不可用' in note for note in broken['notes'])
    assert any('透气度' in warning and '不可用' in warning for warning in data['warnings'])
    others = [item for name, item in results.items() if name != '透气度']
    assert len(others) == 8
    assert all(item['available'] and isinstance(item['value'], float) for item in others)


def test_all_targets_unavailable_still_reports_validation_error():
    import copy
    engine = copy.deepcopy(get_engine())
    engine.paper['softwood']['targets'] = {'透气度': engine.paper['softwood']['targets']['透气度']}
    values = dict(engine.examples['softwood'], fiber_length_arithmetic_mm=100)
    with pytest.raises(ValueError, match='可计算范围'):
        engine.predict('softwood', features=values)


def test_chain_mode_flags_low_reliability_targets_explicitly(client):
    data = client.post('/api/v1/prediction/degree', json={'species': 'softwood', 'degree': 50}).json()
    low = [item for item in data['paper'] if item['reliability'] == 'low']
    normal = [item for item in data['paper'] if item['reliability'] == 'normal']
    assert low and normal
    for item in low:
        assert not item['model_reliable'] or item['unreliable_inputs']
        assert item['reliability_hint'].startswith('整链低可靠')
    for item in normal:
        assert item['model_reliable'] and not item['unreliable_inputs']
        assert '整链' in item['reliability_hint'] and '低可靠' not in item['reliability_hint']
    # The status text stays compatible with existing clients.
    assert {item['status'] for item in data['paper'] if item['in_range']} <= {'整链参考'}
    fiber = client.post('/api/v1/prediction/fiber', json={'species': 'softwood', 'features': example()}).json()
    assert all(item['reliability_hint'] is None and item['available'] for item in fiber['paper'])
