from literature_rag.application.citation_policy import (
    answer_citation_issues, citation_records, invalid_references, normalize_fullwidth_citations,
)
from literature_rag.application.agent_loop import AgentLoop, AgentBudget
from literature_rag.adapters.providers.agent_chat import ToolCall, Decision, ChatAgentAdapter


class Fake:
    tool_messages=staticmethod(ChatAgentAdapter.tool_messages)
    def __init__(self, decisions):
        self.decisions=iter(decisions)
        self.requests=[]
    def decide(self,messages,schemas,timeout,max_tokens):
        self.requests.append((list(messages),schemas,timeout))
        return next(self.decisions)


def decision(text='',calls=None):
    return Decision(text,calls or [],dict(role='assistant',content=text),None,'stop')


def test_types_and_failures():
    r=dict(status='completed',result=dict(ref='[1]'))
    assert citation_records('query_experiment_data',r)[0]['kind']=='experiment_query'
    assert citation_records('calculate_change',r)[0]['kind']=='calculation'
    assert citation_records('describe_experiment_data',r)==[]
    assert citation_records('query_experiment_data',dict(r,status='failed'))==[]
    assert invalid_references('text [1] [99] [T15] [1,2]',{'[1]'})==['[1,2]','[99]','[T15]']


def run_case(final,repair,tool='query_experiment_data',status='completed',budget=None):
    arguments = (dict(reason='test',views=['fiber.v_sample_overview']) if tool=='describe_experiment_data'
                 else dict(reason='test',sql='SELECT 1'))
    adapter=Fake([decision(calls=[ToolCall('call',tool,arguments)]),
        decision('draft [1]'),decision(final),decision(repair)])
    result=AgentLoop(adapter,lambda *a:dict(status=status,result=dict(ref='[1]',rows=[[61]])),
        lambda s:None,budget).run('q','run')
    return result,adapter


def test_unknown_reference_repaired_once_without_tools():
    r,a=run_case('61 rows [3]','61 rows [1]')
    assert r['status']=='completed' and r['answer']=='61 rows [1]'
    assert r['citation_validation']['status']=='repaired'
    assert r['model_calls'][-1]['stage']=='citation_repair'
    assert not a.requests[-1][1]


def test_failed_query_cannot_create_reference():
    r,a=run_case('61 rows [1]','查询失败，无法确认数量。',status='failed')
    assert r['citation_validation']['available_records']==[]
    assert r['answer']=='查询失败，无法确认数量。'


def test_directory_cannot_create_reference():
    r,_=run_case('61 rows [1]','61 rows [1]',tool='describe_experiment_data')
    assert r['status']=='failed' and r['answer']==''
    assert r['citation_validation']['status']=='failed'
    assert r['citation_validation']['attempts'][-1]['answer']=='61 rows [1]'


def test_repair_respects_call_budget():
    r,_=run_case('61 rows [2]','unused',budget=AgentBudget(max_model_calls=3))
    assert r['status']=='failed' and r['answer']==''
    assert len(r['model_calls'])==3


def test_valid_reference_needs_no_extra_call():
    r,_=run_case('61 rows [1]','unused')
    assert r['citation_validation']['status']=='passed'
    assert len(r['model_calls'])==3


def test_withheld_evidence_not_citable():
    adapter=Fake([decision(calls=[ToolCall('call','search_literature',dict(query='q',reason='test'))]),
        decision('answer [1]'),decision('answer [1]'),decision('证据未送达，无法确认。')])
    raw=dict(status='completed',result=dict(evidence=[dict(ref='[1]',text='x'*50000)]))
    r=AgentLoop(adapter,lambda *a:raw,lambda s:None,AgentBudget(max_context_chars=24000)).run('q','run')
    assert r['citation_validation']['available_records']==[]
    assert '[1]' not in r['answer']


def test_website_checks_persisted_ledger():
    from app.agent_answer import adapt_run
    r=adapt_run(dict(status='completed',answer='61 rows [3]',review_status='completed'),[],[],10)
    assert r['status']=='failed' and r['answer']==''
    assert r['reason_code']=='invalid_citations'
    assert r['agent_run']['citation_boundary_failure']['rejected_answer']=='61 rows [3]'


def test_missing_literature_citations_use_delivered_paper_evidence_for_answered_requirements():
    item = dict(requirement=dict(role='literature'), status='partial', reported=dict(refs=['[2]']))
    delivered = {'[1]': dict(kind='experiment_query'), '[2]': dict(kind='source_text')}
    report = dict(items=[item])
    assert answer_citation_issues('Paper finding.', delivered, report) == {'missing_literature_citations': True}
    assert answer_citation_issues('Paper finding [2].', delivered, report) == {}
    assert answer_citation_issues('Paper not verified.', delivered, dict(items=[dict(item, status='missing')])) == {}
    assert answer_citation_issues('61 rows.', delivered, dict(items=[dict(item, requirement=dict(role='sql'))])) == {}
    assert answer_citation_issues('Paper not verified.', {'[1]': delivered['[1]']}, report) == {}


def test_website_preserves_missing_literature_citations_reason():
    from app.agent_answer import adapt_run
    r = adapt_run(dict(status='failed', answer='', stop_reason='missing_literature_citations'), [], [], 10)
    assert r['status'] == 'failed'
    assert r['reason_code'] == 'missing_literature_citations'


def test_obfuscated_unicode_and_spaced_citations_are_rejected():
    for sample in (
        '结论 [\u200b99\u200b]',
        '结论 [\u200b1\u200b]',
        '结论 [\ufeff1\ufeff]',
        '结论 ［９９］',
        '结论 ［１］',
        '结论 [ 1 ]',
        '结论 [ 99 ]',
        '结论 [1] 以及 ［１］',
        '结论 [₉]',
    ):
        assert invalid_references(sample, {'[1]'}), sample
    delivered = {'[1]': dict(kind='source_text')}
    report = dict(items=[dict(requirement=dict(role='literature'), status='verified', reported=dict(refs=['[1]']))])
    issues = answer_citation_issues('结论 ［１］。', delivered, report)
    assert issues.get('invalid_refs') and issues.get('missing_literature_citations') is True


def test_scientific_zero_intervals_and_year_ranges_are_not_falsely_flagged():
    text = '归一化系数位于 [0, 1]，采样覆盖 [0, 100]、[0-1] 与 [2020-2024]、[1995–2020] [1]。'
    assert invalid_references(text, {'[1]'}) == []
    assert invalid_references('异常引用 [0] [1,2] [1-3] [99] [T15] [txt_ab12]', {'[1]'}) == [
        '[0]', '[1,2]', '[1-3]', '[99]', '[T15]', '[txt_ab12]',
    ]


def test_normalize_fullwidth_citations_canonicalizes_only_allowed_fullwidth_refs():
    allowed = {'[1]', '[2]'}
    normalized, count = normalize_fullwidth_citations('结论［1］［２］，以及［2]和[１]与标准[1]。', allowed)
    assert normalized == '结论[1][2]，以及[2]和[1]与标准[1]。'
    assert count == 4

    for unchanged in ('结论［99］', '结论［０］', '结论[\u200b1\u200b]', '结论[ 1 ]', '结论[₉]', '结论［1,2］'):
        out, n = normalize_fullwidth_citations(unchanged, allowed)
        assert out == unchanged and n == 0
        assert invalid_references(out, allowed), unchanged


def test_answer_citation_issues_reports_format_hint_for_non_canonical_allowed_refs():
    delivered = {'[1]': dict(kind='source_text')}
    report = dict(items=[dict(requirement=dict(role='literature'), status='verified', reported=dict(refs=['[1]']))])
    for sample in ('结论 ［１］。', '结论 [ 1 ]。', '结论 [\u200b1\u200b]。'):
        issues = answer_citation_issues(sample, delivered, report)
        assert issues['non_canonical_format_refs']
        assert 'ASCII' in issues['format_hint']

    unknown = answer_citation_issues('结论 [99]。', delivered, report)
    assert unknown == {'invalid_refs': ['[99]'], 'missing_literature_citations': True}


def test_agent_loop_canonicalizes_allowed_fullwidth_citations_without_extra_repair_call():
    r, _ = run_case('61 rows ［1］。', 'unused')
    assert r['status'] == 'completed'
    assert r['answer'] == '61 rows [1]。'
    assert r['citation_validation']['status'] == 'passed'
    assert r['citation_validation']['normalizations'] == ['fullwidth_citation_brackets']
    assert len(r['model_calls']) == 3

    bad, _ = run_case('61 rows ［99］。', '61 rows ［1］。')
    assert bad['status'] == 'completed'
    assert bad['answer'] == '61 rows [1]。'
    assert bad['citation_validation']['status'] == 'repaired'
    assert bad['citation_validation']['normalizations'] == ['fullwidth_citation_brackets_on_repair']
    assert len(bad['model_calls']) == 4

    spaced, adapter = run_case('61 rows [ 1 ]。', '61 rows [1]。')
    assert spaced['status'] == 'completed'
    assert spaced['answer'] == '61 rows [1]。'
    assert spaced['citation_validation']['status'] == 'repaired'
    repair_payload = adapter.requests[-1][0][-1]['content']
    assert 'non_canonical_format_refs' in repair_payload
    assert 'format_hint' in repair_payload


def test_identifier_zero_subscript_is_not_flagged_as_invalid_citation():
    # Replay a1b3c22b FSHO-M11: `row[0].raw_row_count = 5` must not be flagged as invalid ref [0].
    ok = '指标：`row[0].raw_row_count = 5`，`rows[0].value = 0.17856`，`data_1[0]` [2]。'
    assert invalid_references(ok, {'[2]'}) == []

    # Standalone [0], Chinese-adjacent [0], spaced [ 0 ], and non-zero subscripts like row[99] remain rejected.
    assert invalid_references('异常引用 [0]', {'[2]'}) == ['[0]']
    assert invalid_references('结论[0]', {'[2]'}) == ['[0]']
    assert invalid_references('row[ 0 ]', {'[2]'}) == ['[ 0 ]']
    assert invalid_references('row[99]', {'[2]'}) == ['[99]']
