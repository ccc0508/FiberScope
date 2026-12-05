from app.experiment_result_metadata import output_metadata

ROWS = [('v_fiber_paper_analysis', name, 'numeric') for name in
    ['tensile_index', 'fines_length_pct', 'air_permeability', 'folding_endurance_raw']]


def metadata(projection, names, source='fiber.v_fiber_paper_analysis'):
    return output_metadata(f'SELECT {projection} FROM {source}', names, ROWS)


def test_units_follow_source_not_alias():
    result = metadata('tensile_index AS percent, fines_length_pct AS tensile_index', ['percent', 'tensile_index'])
    assert result[0]['unit'] == 'N·m/g'
    assert 'unit_note' not in result[0]
    assert result[1]['unit'] == '%'
    assert '10%' in result[1]['unit_note']


def test_aggregates_and_uncertain_units():
    result = metadata('ROUND(AVG(tensile_index),2), COUNT(*), MAX(air_permeability), folding_endurance_raw', ['avg','count','max','raw'])
    assert [r['unit'] for r in result] == ['N·m/g','个','μm/(Pa·s)',None]
    assert result[2]['unit_status'] == 'tentative'
    assert result[3]['unit_status'] == 'unconfirmed'


def test_arithmetic_does_not_inherit_misleading_unit():
    result = metadata('tensile_index/100 AS tensile_index', ['tensile_index'])
    assert result[0]['unit'] is None
    assert result[0]['unit_status'] == 'unconfirmed'


def test_star_and_derived_alias():
    assert metadata('*', [r[1] for r in ROWS])[0]['unit'] == 'N·m/g'
    result = metadata('q.value', ['value'], '(SELECT AVG(tensile_index) AS value FROM fiber.v_fiber_paper_analysis) q')
    assert result[0]['unit'] == 'N·m/g'


def test_duplicate_names_are_positional():
    result = metadata('a.tensile_index AS value,b.fines_length_pct AS value', ['value','value'],
        'fiber.v_fiber_paper_analysis a CROSS JOIN fiber.v_fiber_paper_analysis b')
    assert [r['position'] for r in result] == [0,1]
    assert [r['unit'] for r in result] == ['N·m/g','%']


def test_union_units_check_both_branches_by_position():
    left = 'SELECT tensile_index AS value FROM fiber.v_fiber_paper_analysis'
    same = output_metadata(f'{left} UNION ALL {left}', ['value'], ROWS)
    assert same[0]['unit'] == 'N·m/g'
    mixed = output_metadata(
        f'{left} UNION ALL SELECT fines_length_pct FROM fiber.v_fiber_paper_analysis',
        ['value'], ROWS,
    )
    assert mixed[0]['unit_status'] == 'unconfirmed'



CROSS_ROWS = ROWS + [('v_beating_analysis', name, 'numeric') for name in ['tensile_index', 'fines_length_pct']]


def test_union_across_views_merges_matching_units_and_unions_sources():
    query = ('SELECT tensile_index AS value FROM fiber.v_fiber_paper_analysis '
             'UNION ALL SELECT tensile_index FROM fiber.v_beating_analysis')
    result = output_metadata(query, ['value'], CROSS_ROWS)
    assert result[0]['unit'] == 'N·m/g'
    assert result[0]['unit_status'] == 'confirmed'
    assert result[0]['source_columns'] == ['fiber.v_fiber_paper_analysis.tensile_index',
                                           'fiber.v_beating_analysis.tensile_index']


def test_union_across_views_conflicting_units_degrade_with_conflict_detail():
    query = ('SELECT tensile_index AS value FROM fiber.v_fiber_paper_analysis '
             'UNION ALL SELECT fines_length_pct FROM fiber.v_beating_analysis')
    result = output_metadata(query, ['value'], CROSS_ROWS)
    assert result[0]['unit'] is None and result[0]['unit_status'] == 'unconfirmed'
    assert {c['unit'] for c in result[0]['unit_conflict']} == {'N·m/g', '%'}
    assert 'unit_note' not in result[0]


def test_union_unit_status_must_match_not_just_unit():
    # Same (None) unit but different status: confirmed count vs unconfirmed raw value.
    query = ('SELECT folding_endurance_raw AS value FROM fiber.v_fiber_paper_analysis '
             'UNION ALL SELECT AVG(air_permeability) FROM fiber.v_fiber_paper_analysis')
    result = output_metadata(query, ['value'], ROWS)
    assert result[0]['unit'] is None and result[0]['unit_status'] == 'unconfirmed'


def test_three_branch_union_and_derived_union_keep_units():
    branch = 'SELECT tensile_index AS value FROM fiber.v_fiber_paper_analysis'
    other = 'SELECT tensile_index FROM fiber.v_beating_analysis'
    result = output_metadata(f'{branch} UNION ALL {other} UNION ALL {branch}', ['value'], CROSS_ROWS)
    assert result[0]['unit'] == 'N·m/g'
    derived = output_metadata(f'SELECT AVG(u.value) FROM ({branch} UNION ALL {other}) u', ['avg'], CROSS_ROWS)
    assert derived[0]['unit'] == 'N·m/g'
    assert len(derived[0]['source_columns']) == 2


def test_distinct_aggregates_keep_units():
    result = metadata('AVG(DISTINCT tensile_index), SUM(DISTINCT fines_length_pct), COUNT(DISTINCT tensile_index)',
                      ['avg', 'sum', 'count'])
    assert [r['unit'] for r in result] == ['N·m/g', '%', '个']


def test_window_functions_keep_units():
    result = metadata(
        'AVG(tensile_index) OVER (PARTITION BY fines_length_pct), '
        'SUM(tensile_index) OVER (ORDER BY tensile_index ROWS BETWEEN 1 PRECEDING AND CURRENT ROW), '
        'MIN(tensile_index) OVER (), MAX(fines_length_pct) OVER (), '
        'LAG(tensile_index) OVER (ORDER BY tensile_index), LEAD(tensile_index, 1) OVER (ORDER BY tensile_index), '
        'FIRST_VALUE(tensile_index) OVER (ORDER BY tensile_index), LAST_VALUE(tensile_index) OVER (ORDER BY tensile_index), '
        'NTH_VALUE(tensile_index, 2) OVER (ORDER BY tensile_index)',
        [f'c{i}' for i in range(9)])
    assert [r['unit'] for r in result] == ['N·m/g', 'N·m/g', 'N·m/g', '%'] + ['N·m/g'] * 5


def test_window_rankings_and_mixed_lag_defaults_stay_unknown():
    result = metadata('ROW_NUMBER() OVER (ORDER BY tensile_index), '
                      'LAG(tensile_index, 1, 0) OVER (ORDER BY tensile_index), '
                      'LAG(tensile_index, 1, fines_length_pct) OVER (ORDER BY tensile_index), '
                      'LAG(tensile_index, 1, tensile_index) OVER (ORDER BY tensile_index)',
                      ['rn', 'lag0', 'lagmixed', 'lagsame'])
    assert [r['unit_status'] for r in result[:3]] == ['unconfirmed'] * 3
    assert result[3]['unit'] == 'N·m/g'


def test_numeric_casts_keep_units():
    result = metadata('CAST(tensile_index AS DOUBLE PRECISION), tensile_index::float, '
                      'CAST(tensile_index AS REAL), CAST(fines_length_pct AS NUMERIC(10, 2)), '
                      'CAST(AVG(DISTINCT tensile_index) AS FLOAT), CAST(tensile_index AS TEXT)',
                      [f'c{i}' for i in range(6)])
    assert [r['unit'] for r in result[:5]] == ['N·m/g', 'N·m/g', 'N·m/g', '%', 'N·m/g']
    assert result[5]['unit_status'] == 'unconfirmed'
