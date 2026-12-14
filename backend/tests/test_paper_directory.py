import json
import sqlite3
from pathlib import Path
from literature_rag.application.paper_directory import find_referenced_papers, load_paper_directory


def test_directory_identity_is_hash_bound_and_preserves_unknowns(tmp_path):
    metadata = json.loads((Path(__file__).parents[1]/'literature_rag/application/paper_identities.json').read_text('utf8'))
    li = 'doc_0fcf2a50cfa02d21'
    mot = 'doc_95f63c52fdb78ea6'
    with sqlite3.connect(tmp_path/'metadata.sqlite3') as db:
        db.executescript('CREATE TABLE documents(id TEXT,filename TEXT,file_hash TEXT);CREATE TABLE chunks(document_id TEXT);')
        db.executemany('INSERT INTO documents VALUES(?,?,?)', [(li,'renamed.pdf',metadata[li]['pdf_sha256']),
            (mot,'s10570.pdf',metadata[mot]['pdf_sha256']), ('new-doc','Li-2020.pdf','unknown')])
        db.executemany('INSERT INTO chunks VALUES(?)', [(li,), (mot,), ('new-doc',)])
    directory = {r['document_id']:r for r in load_paper_directory(tmp_path)}
    assert directory[li]['authors'] == ['Kunpeng Li','Lihong Zhao','Beihai He']
    assert directory[li]['year'] == 2020 and directory[li]['title']
    assert directory[mot]['year'] == 2019 and 'Motamedian' in directory[mot]['authors'][0]
    assert directory['new-doc']['identity_status'] == 'unverified'
    with sqlite3.connect(tmp_path/'metadata.sqlite3') as db:
        db.execute('UPDATE documents SET file_hash=? WHERE id=?', ('different', li))
    changed = {r['document_id']:r for r in load_paper_directory(tmp_path)}
    assert changed[li]['identity_status'] == 'unverified' and changed[li]['authors'] == []


def test_find_referenced_papers_matches_library_citations_with_proximity_and_ignores_wrapper():
    directory = [
        dict(document_id='doc_li2020', authors=['Kunpeng Li', 'Lihong Zhao'], year=2020,
             label='Li、Zhao与He（2020）', title='Probing Effect of PFI Refining'),
        dict(document_id='doc_li2023', authors=['Ming Li', 'Kaitang Hu'], year=2023,
             label='Li、Hu与Shao（2023）', title='Tensile strength estimation of recycled paper'),
        dict(document_id='doc_clsm', authors=['李嘉庆', '沈文浩'], year=2020,
             label='李嘉庆等（2020）', title='纸张三维结构的CLSM表征及纸张特性研究'),
        dict(document_id='doc_mot', authors=['Hamid Reza Motamedian'], year=2019,
             label='Motamedian等（2019）', title='Mechanisms of strength and stiffness improvement'),
    ]
    # Author+year proximity distinguishes Li (2023) + CLSM (2020) without falsely matching Li (2020).
    q_mixed = '对比Li等（2023）与《纸张三维结构的CLSM表征及纸张特性研究》（2020）的结论。'
    assert [doc_id for doc_id, _ in find_referenced_papers(directory, q_mixed)] == ['doc_li2023', 'doc_clsm']

    # Benchmark prompt wrapper is stripped before matching.
    wrapped_non_paper = '# 作答说明\n可使用Motamedian等（2019）等八篇论文。\n\n## 本题\n你好！请简短回应。'
    assert find_referenced_papers(directory, wrapped_non_paper) == []

    # External paper not in directory produces no match.
    assert find_referenced_papers(directory, 'Smith等（2025）的表1写了什么？') == []
