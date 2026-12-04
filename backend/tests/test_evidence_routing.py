import json
from literature_rag.application.paper_directory import (
    matching_paper_ids, paper_scope_conflict, routing_catalog, routing_catalog_prompt,
)
from literature_rag.application.task_coverage import CoverageItem, coverage_report, completion_feedback
from literature_rag.application.specialist_agent import SpecialistCoordinator
from tests.test_specialist_agent import Fake, route, answer, tool


def test_catalog_only_includes_active_documents_and_preserves_unknown_identity():
    items = routing_catalog([
        {'document_id': 'doc_cec3e2f8b5abaa89', 'filename': 'renamed.pdf'},
        {'document_id': 'new-doc', 'title': 'New study', 'filename': 'new.pdf'},
    ])
    assert len(items) == 2
    assert items[0]['filename'] == 'renamed.pdf'
    assert items[0]['label'] == 'Morais与Curto（2022）'
    assert items[1]['title'] == 'New study' and items[1]['topics'] == ''
    assert routing_catalog([]) == []
    prompt = routing_catalog_prompt(items)
    assert 'Morais与Curto' in prompt and 'New study' in prompt
    assert 'doc_cec3e2f8b5abaa89' not in prompt and 'renamed.pdf' not in prompt
    assert 'metadata_status' not in prompt


def test_planner_sees_catalog_without_forwarding_it_to_sql():
    a = Fake([route('direct', answer='打浆度是描述浆料滤水性能的指标。')])
    r = SpecialistCoordinator(a, lambda *a: 1/0, lambda s: None,
        paper_directory=[{'document_id': 'new-doc', 'title': 'PFI study'}]).run('打浆度是什么', 'r')
    assert 'PFI study' in a.requests[0][0][0]['content']
    assert r['routing_catalog'][0]['document_id'] == 'new-doc'
    assert r['budget_usage']['tools'] == 0


def test_partial_requires_gap_and_real_delivered_evidence():
    needs = [dict(requirement_id='need_1', role='literature', source_quote='解释机制', paper_quote='A')]
    event = dict(request={'tool':'read_section'}, model_delivery={'status':'delivered'},
        result={'status':'completed','result':{'sources':[{'ref':'[1]','document_id':'A','text':'关联'}]}})
    item = CoverageItem(requirement_id='need_1',status='partial',document_id='A',refs=['[1]'],finding='有相关证据')
    report = coverage_report(needs,[item],{'tool_calls':[event]})
    assert 'missing_gap' in report['items'][0]['errors']
    item.gap = '没有因果实验'
    report = coverage_report(needs,[item],{'tool_calls':[event]})
    assert report['evidence_adequacy'] == 'partial' and not report['complete']
    event['model_delivery']['status'] = 'withheld'
    assert coverage_report(needs,[item],{'tool_calls':[event]})['evidence_adequacy'] == 'insufficient'


def test_empty_checklist_is_not_sufficient():
    assert coverage_report([], [], {})['evidence_adequacy'] == 'insufficient'
    assert not coverage_report([], [], {})['complete']


def test_partial_evidence_reaches_parent_with_gap_and_no_new_budget():
    req=dict(role='literature',source_quote='解释机制',paper_quote='A')
    partial=json.dumps(dict(status='insufficient_evidence',summary='有关联[1]，因果未确认',
        coverage=[dict(requirement_id='need_1',status='partial',document_id='A',refs=['[1]'],
                       finding='有关联',gap='没有因果证据')]),ensure_ascii=False)
    a=Fake([route('literature',requirements=[req]),tool('read_section',{'document_id':'A','section_id':'s','reason':'核查'}),
            answer(partial),answer(partial),answer('论文报告关联[1]，因果仍未确认。一般原理解释（非本次文献证实）：需控制条件判断。')])
    def execute(*args):return dict(status='completed',result={'sources':[{'ref':'[1]','document_id':'A','text':'关联'}]})
    r=SpecialistCoordinator(a,execute,lambda s:None).run('A解释机制','r')
    assert r['status']=='completed'
    assert r['children'][0]['coverage_report']['evidence_adequacy']=='partial'
    assert r['children'][0]['trace']['coverage_retry_requested']
    assert r['budget_usage']['model']==5 and r['budget_usage']['tools']==1
    parent=json.loads(a.requests[-1][0][1]['content'])
    assert parent['specialists'][0]['coverage_report']['items'][0]['reported']['gap']=='没有因果证据'
    assert parent['allowed_refs'][0]['ref']=='[1]'


def test_unresolved_origin_check_overrides_self_reported_verified():
    needs = [dict(requirement_id='need_1', role='literature', source_quote='比较来源', paper_quote='A')]
    event = dict(request={'tool':'read_section'}, model_delivery={'status':'delivered'},
        result={'status':'completed','result':{'sources':[{'ref':'[1]','document_id':'A','text':'Public dataset'}]}})
    item = CoverageItem(requirement_id='need_1', status='verified', document_id='A',
        refs=['[1]'], finding='公开数据集', checks=[dict(aspect='data_origin', status='missing',
        refs=[], finding='', gap='生成方式未说明')])
    report = coverage_report(needs, [item], {'tool_calls':[event]})
    assert report['evidence_adequacy'] == 'partial'
    assert not report['complete']
    assert report['items'][0]['reported']['checks'][0]['gap'] == '生成方式未说明'


def test_facet_evidence_must_have_been_delivered():
    needs = [dict(requirement_id='need_1', role='literature', source_quote='范围', paper_quote='A')]
    event = dict(request={'tool':'read_section'}, model_delivery={'status':'delivered'},
        result={'status':'completed','result':{'sources':[{'ref':'[1]','document_id':'A','text':'table'}]}})
    item = CoverageItem(requirement_id='need_1', status='verified', document_id='A',
        refs=['[1]'], finding='范围', checks=[dict(aspect='numeric_range', status='verified',
        refs=['[2]'], finding='A:1 B:2; min=1 max=2', gap='')])
    report = coverage_report(needs, [item], {'tool_calls':[event]})
    assert 'check_0_unavailable_ref' in report['items'][0]['errors']
    assert not report['complete']
    item.checks[0].refs = ['[1]']
    assert coverage_report(needs, [item], {'tool_calls':[event]})['complete']


def test_matching_paper_ids_supports_partial_titles_authors_chinese_and_new_imports():
    directory = [
        dict(document_id='doc_li2020', filename='li_pfi.pdf',
             title='Probing Effect of Papirindustriens Forskningsinstitut (PFI) Refining on Aggregation Structure of Cellulose: Crystal Packing and Hydrogen-Bonding Network',
             authors=['Kunpeng Li', 'Lihong Zhao', 'Beihai He'], year=2020, label='Li、Zhao与He（2020）'),
        dict(document_id='doc_li2023', filename='li_ml.pdf',
             title='Tensile strength estimation of paper sheets made from recycled wood and non-wood fibers using machine learning',
             authors=['Ming Li', 'Kaitang Hu', 'Suying Shao'], year=2023, label='Li、Hu与Shao（2023）'),
        dict(document_id='doc_morais', filename='morais.pdf',
             title='Challenges in computational materials modelling and simulation: A case-study to predict tissue paper properties',
             authors=['Morais, F.', 'Joana M.R. Curto'], year=2022, label='Morais与Curto（2022）'),
        dict(document_id='doc_uddin', filename='uddin.pdf',
             title='Effect of fibre-quality parameters on pulp properties by using multiple linear regression and artificial neural network',
             authors=['Mohammad Nashir Uddin'], year=2024, label='Uddin等（2024）'),
        dict(document_id='doc_cn', filename='clsm.pdf',
             title='纸张三维结构的CLSM表征及纸张特性研究',
             authors=['李嘉庆', '沈文浩', '郭启'], year=2020, label='李嘉庆等（2020）'),
        dict(document_id='doc_new_en', filename='Zhang_2025_Cellulose_Refining.pdf',
             title='Cellulose Refining Kinetics / 纤维素打浆动力学研究',
             authors=[], year=None, label=''),
        dict(document_id='doc_new_cn', filename='王明2024_纤维素纳米纤丝.pdf',
             title='纤维素纳米纤丝的制备与表征',
             authors=[], year=None, label=''),
        dict(document_id='doc_uploaded', filename='notes.pdf',
             title='Uploaded Pulp Notes', authors=[], year=None, label=''),
    ]

    # Partial English, Chinese, mixed, bilingual, and US/UK spelling titles.
    assert matching_paper_ids(directory, 'Probing Effect of PFI Refining') == {'doc_li2020'}
    assert matching_paper_ids(directory, 'Probing Effect of PFI Refining (2020)') == {'doc_li2020'}
    assert matching_paper_ids(directory, 'predict tissue paper properties') == {'doc_morais'}
    assert matching_paper_ids(directory, 'Effect of fiber-quality parameters on pulp properties') == {'doc_uddin'}
    assert matching_paper_ids(directory, '纸张三维结构的CLSM表征') == {'doc_cn'}
    assert matching_paper_ids(directory, 'CLSM表征') == {'doc_cn'}
    assert matching_paper_ids(directory, '纸张三维结构的CLSM表征（2020）') == {'doc_cn'}
    assert matching_paper_ids(directory, 'Cellulose Refining Kinetics') == {'doc_new_en'}
    assert matching_paper_ids(directory, '纤维素打浆动力学') == {'doc_new_en'}
    assert matching_paper_ids(directory, '纤维素纳米纤丝') == {'doc_new_cn'}
    assert matching_paper_ids(directory, 'Uploaded Pulp') == {'doc_uploaded'}

    # Author + year (including Lastname-first, Chinese names, year suffixes, and dynamic new-import filenames).
    assert matching_paper_ids(directory, 'Morais et al. (2022)') == {'doc_morais'}
    assert matching_paper_ids(directory, 'Morais (2022a)') == {'doc_morais'}
    assert matching_paper_ids(directory, 'Morais & Curto (2022)') == {'doc_morais'}
    assert matching_paper_ids(directory, 'Li, Zhao & He (2020)') == {'doc_li2020'}
    assert matching_paper_ids(directory, '李嘉庆（2020）') == {'doc_cn'}
    assert matching_paper_ids(directory, '李嘉庆、沈文浩（2020）') == {'doc_cn'}
    assert matching_paper_ids(directory, '李嘉庆等（2020）的论文') == {'doc_cn'}
    assert matching_paper_ids(directory, 'Zhang (2025)') == {'doc_new_en'}
    assert matching_paper_ids(directory, '王明等（2024）') == {'doc_new_cn'}

    # Author without year, initials, and co-author / given-name disambiguation.
    full_morais_dir = [
        dict(document_id='doc_morais_full', filename='morais.pdf',
             title='Challenges in computational materials modelling and simulation',
             authors=['Flávia P. Morais', 'Joana M.R. Curto'], year=2022, label='Morais与Curto（2022）'),
    ]
    assert matching_paper_ids(directory, 'Morais') == {'doc_morais'}
    assert matching_paper_ids(directory, 'Morais, F.') == {'doc_morais'}
    assert matching_paper_ids(full_morais_dir, 'Flávia P. Morais') == {'doc_morais_full'}
    assert matching_paper_ids(full_morais_dir, 'Morais, F.') == {'doc_morais_full'}
    assert matching_paper_ids(full_morais_dir, 'F. P. Morais') == {'doc_morais_full'}
    assert matching_paper_ids(full_morais_dir, 'Flávia P. Morais and Joana M.R. Curto') == {'doc_morais_full'}
    assert matching_paper_ids(full_morais_dir, 'Morais, X.') == set()
    assert matching_paper_ids(full_morais_dir, 'Morais, M.') == set()
    assert matching_paper_ids(directory, '李嘉庆等') == {'doc_cn'}
    assert matching_paper_ids(directory, 'Li、Zhao与He') == {'doc_li2020'}
    assert matching_paper_ids(directory, 'Li、Hu与Shao') == {'doc_li2023'}
    assert matching_paper_ids(directory, 'Kunpeng Li') == {'doc_li2020'}
    assert matching_paper_ids(directory, 'K. Li') == {'doc_li2020'}
    assert matching_paper_ids(directory, 'Ming Li') == {'doc_li2023'}
    assert matching_paper_ids(directory, 'Li') == {'doc_li2020', 'doc_li2023'}

    # Guardrails against false positives, year conflicts, and conflicting co-authors with years.
    for unmatched in (
        'Smith (2024)', 'J. Smith (2024)', 'F. Smith (2024)', 'F. P. Smith (2024)', 'Smith (2024a)',
        'Li (2025)', 'Morais (2018)', '李嘉庆（2023）',
        'Li & Smith', 'Li & Smith (2020)', 'Zhang & Li (2020)', 'Smith & Morais (2022)', '陈伟、李嘉庆（2020）',
        'Morais, X.', 'Morais, X. (2022)', 'He', 'Paper', 'the paper', '2020', '纸张', '这篇论文', 'Paper C',
    ):
        assert matching_paper_ids(directory, unmatched) == set(), unmatched

    # Conflict check blocks substituting verified papers for unmatched explicit citations, not unverified uploads.
    for citation in ('Smith (2024)', 'J. Smith (2024)', 'F. Smith (2024)', 'F. P. Smith (2024)',
                     'Smith (2024a)', 'Morais (2018)', 'Smith & Morais (2022)', '王五（2024a）'):
        assert paper_scope_conflict(directory, citation, 'doc_morais') is True, citation
        assert paper_scope_conflict(directory, citation, 'doc_uploaded') is False, citation
    assert paper_scope_conflict(directory, 'Li & Smith (2020)', 'doc_li2020') is True
    assert paper_scope_conflict(directory, '陈伟、李嘉庆（2020）', 'doc_cn') is True
    assert paper_scope_conflict(directory, '生活用纸性能预测那篇论文', 'doc_morais') is False
