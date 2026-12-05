from types import SimpleNamespace
from app.experiment_errors import field_diagnostic

SCHEMA={'v_sample_overview':['sample_id','canonical_code'],
        'v_fiber_paper_analysis':['sample_id','tensile_index','fiber_length_weighted_mm']}
def error(code,message):return SimpleNamespace(sqlstate=code,diag=SimpleNamespace(message_primary=message))

def test_wrong_view():
    r=field_diagnostic(error('42703','column "fiber_length_weighted_mm" does not exist'),
        'SELECT fiber_length_weighted_mm FROM fiber.v_sample_overview',SCHEMA)
    assert r['diagnostic']['available_in']==['fiber.v_fiber_paper_analysis']
    assert not r['diagnostic']['candidate_scopes'][0]['sources'][0]['has_column']

def test_typo():
    r=field_diagnostic(error('42703','column "tensil_index" does not exist'),
        'SELECT tensil_index FROM fiber.v_fiber_paper_analysis',SCHEMA)
    assert r['diagnostic']['available_in']==[]
    assert 'tensile_index' in r['diagnostic']['candidate_scopes'][0]['sources'][0]['similar_columns']

def test_ambiguous():
    r=field_diagnostic(error('42702','column reference "sample_id" is ambiguous'),
        'SELECT sample_id FROM fiber.v_sample_overview a JOIN fiber.v_fiber_paper_analysis b ON a.sample_id=b.sample_id',SCHEMA)
    assert r['error_code']=='ambiguous_column'
    assert {s['alias'] for s in r['diagnostic']['candidate_scopes'][0]['sources']}=={'a','b'}

def test_no_raw_error_leak():
    r=field_diagnostic(error('42703','private connection secret'), 'SELECT x FROM fiber.v_sample_overview',SCHEMA)
    assert 'secret' not in str(r) and not r['diagnostic']['column_identified']

def test_nested_scope():
    r=field_diagnostic(error('42703','column "tensil_index" does not exist'),
        'SELECT * FROM fiber.v_sample_overview s WHERE EXISTS(SELECT tensil_index FROM fiber.v_fiber_paper_analysis f)',SCHEMA)
    assert r['diagnostic']['candidate_scopes'][0]['sources'][0]['alias']=='f'

def test_other_errors_not_field_errors():
    assert field_diagnostic(error('57014','timeout'),'SELECT 1',SCHEMA) is None



def test_unquoted_qualified_column_is_recognized():
    r=field_diagnostic(error('42703','column a.tensil_index does not exist'),
        'SELECT a.tensil_index FROM fiber.v_fiber_paper_analysis a',SCHEMA)
    assert r['diagnostic']['requested_column']=='tensil_index'
    assert r['diagnostic']['requested_qualifier']=='a'
    assert 'tensile_index' in r['diagnostic']['candidate_scopes'][0]['sources'][0]['similar_columns']


def test_qualified_quoted_column_is_recognized():
    r=field_diagnostic(error('42703','column t."fiber_length_weighted_mm" does not exist'),
        'SELECT t.fiber_length_weighted_mm FROM fiber.v_sample_overview t',SCHEMA)
    assert r['diagnostic']['requested_column']=='fiber_length_weighted_mm'
    assert r['diagnostic']['requested_qualifier']=='t'
    assert r['diagnostic']['available_in']==['fiber.v_fiber_paper_analysis']


def test_qualifier_selects_matching_ast_column():
    r=field_diagnostic(error('42703','column b.canonical_code does not exist'),
        'SELECT a.canonical_code, b.canonical_code FROM fiber.v_sample_overview a '
        'JOIN fiber.v_fiber_paper_analysis b ON a.sample_id=b.sample_id',SCHEMA)
    assert r['diagnostic']['requested_qualifier']=='b'
    sources=r['diagnostic']['candidate_scopes'][0]['sources']
    assert {s['alias']:s['has_column'] for s in sources}=={'a':True,'b':False}


def test_unquoted_names_not_in_query_are_not_leaked():
    for message in ('column secret_table.password does not exist','column password does not exist',
                    'column s.tensil_index does not exist'):
        r=field_diagnostic(error('42703',message),
            'SELECT a.tensil_index FROM fiber.v_fiber_paper_analysis a',SCHEMA)
        assert 'password' not in str(r) and 'secret' not in str(r)
        assert r['diagnostic']=={'column_identified':False}


def test_localized_unquoted_qualified_message():
    r=field_diagnostic(error('42703','字段 f.tensil_index 不存在'),
        'SELECT f.tensil_index FROM fiber.v_fiber_paper_analysis f',SCHEMA)
    assert r['diagnostic']['requested_column']=='tensil_index'
