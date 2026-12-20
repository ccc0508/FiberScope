import json
import sqlite3
from pathlib import Path

from literature_rag.application.paper_catalog import connect, initialize
from literature_rag.application.paper_discovery import list_papers
from literature_rag.application.tools import ListPapers


def library(tmp_path):
    root = tmp_path / 'library'
    root.mkdir()
    with sqlite3.connect(root / 'metadata.sqlite3') as db:
        db.executescript('''CREATE TABLE documents(id TEXT PRIMARY KEY, filename TEXT, file_hash TEXT);
                           CREATE TABLE chunks(document_id TEXT, page_start INTEGER, chunk_index INTEGER, text TEXT);''')
        rows = [
            ('doc_a', 'a.pdf', 'hash-a', 'Morais paper body', 'Flávia P. Morais', 2022, '10.1000/a'),
            ('doc_b', 'b.pdf', 'hash-b', 'Curto paper body', 'Joana M.R. Curto', 2022, '10.1000/b'),
            ('doc_c', 'c.pdf', 'hash-c', 'Li paper body', 'Ming Li', 2023, '10.1000/c'),
            ('doc_d', 'd.pdf', 'hash-d', 'Lihong paper body', 'Lihong Zhao', 2022, '10.1000/d'),
        ]
        for did, fn, digest, body, author, year, doi in rows:
            db.execute('INSERT INTO documents VALUES (?,?,?)', (did, fn, digest))
            db.execute('INSERT INTO chunks VALUES (?,?,?,?)', (did, 1, 0, body))
    catalog = tmp_path / 'catalog.sqlite3'
    initialize(catalog, root)
    with connect(catalog) as db:
        for did, fn, digest, body, author, year, doi in rows:
            db.execute('INSERT INTO identities(document_id,pdf_sha256,title,authors,year,label,provenance,doi,abstract) VALUES (?,?,?,?,?,?,?,?,?)',
                       (did, digest, fn.replace('.pdf', ' paper'), json.dumps([author]), year,
                        f'{author} ({year})', '{}', doi, body))
    return root, catalog


def ids(result):
    return [item['document_id'] for item in result['documents']]


def test_authors_and_year_are_hard_filters(tmp_path):
    root, catalog = library(tmp_path)
    assert ids(list_papers(root, '', 0, catalog_path=catalog, authors=['Morais'], year=2022)) == ['doc_a']
    assert ids(list_papers(root, '', 0, catalog_path=catalog, authors=['Morais'], year=2023)) == []
    assert ids(list_papers(root, '', 0, catalog_path=catalog, authors=['Li'], year=2022)) == []
    assert ids(list_papers(root, '', 0, catalog_path=catalog, authors=['Ming Li'], year=2023)) == ['doc_c']


def test_doi_normalization_and_unknown_author(tmp_path):
    root, catalog = library(tmp_path)
    assert ids(list_papers(root, '', 0, catalog_path=catalog, doi='https://doi.org/10.1000/a')) == ['doc_a']
    assert ids(list_papers(root, '', 0, catalog_path=catalog, doi='doi:10.1000/missing')) == []
    assert ids(list_papers(root, '', 0, catalog_path=catalog, authors=['Nobody'])) == []


def test_legacy_query_does_not_treat_experimental_count_as_publication_year(tmp_path):
    root, catalog = library(tmp_path)
    assert ids(list_papers(root, 'Morais 2021 paper', 0, catalog_path=catalog)) == []
    # The numeric condition is not a date. Metadata may not contain it, so the
    # lexical branch can return no candidate while semantic body lookup remains available.
    result = list_papers(root, 'Li 2000 revolutions', 0, catalog_path=catalog)
    assert result['semantic_status'] == 'disabled'
    assert ids(result) == []


def test_tool_schema_accepts_structured_identity_filters_without_breaking_old_call():
    old = ListPapers.model_validate({'tool': 'list_papers', 'query': 'Li 2023', 'offset': 0,
                                     'reason': 'identity lookup'})
    assert old.authors is None and old.year is None and old.doi is None
    structured = ListPapers.model_validate({'tool': 'list_papers', 'query': 'tensile',
                                            'authors': ['Ming Li'], 'year': 2023,
                                            'doi': '10.1000/a', 'offset': 5,
                                            'reason': 'identity lookup'})
    assert structured.authors == ['Ming Li'] and structured.year == 2023
    assert structured.doi == '10.1000/a' and structured.offset == 5
