"""Automated OpenAPI <-> docs/API_CONTRACT.md drift detection tests."""
from __future__ import annotations

from pathlib import Path
import re

from app.literature import LiteratureSettings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
API_CONTRACT_PATH = ROOT / 'docs' / 'API_CONTRACT.md'
LITERATURE_QA_PATH = ROOT / 'docs' / 'LITERATURE_QA.md'

HTTP_METHODS = frozenset({'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'})
ACTIVE_TABLE_ROW = re.compile(
    r'^\|\s*(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s*\|\s*`?(/api/v1/[^\s`|]+)`?\s*\|'
)


def _openapi_endpoints() -> set[tuple[str, str]]:
    schema = create_app().openapi()
    endpoints: set[tuple[str, str]] = set()
    for path, operations in schema.get('paths', {}).items():
        for method in operations:
            verb = method.upper()
            if verb in HTTP_METHODS:
                endpoints.add((verb, path))
    return endpoints


def _documented_active_endpoints(markdown: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    in_retired_section = False
    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        if line.startswith('#'):
            heading = line.lstrip('#').strip()
            if line.startswith('## '):
                in_retired_section = '已下线' in heading
            continue
        if in_retired_section:
            continue
        match = ACTIVE_TABLE_ROW.match(line)
        if match:
            found.append((match.group(1).upper(), match.group(2)))
    return found


def test_openapi_endpoints_match_api_contract_exactly():
    openapi_endpoints = _openapi_endpoints()
    assert openapi_endpoints, 'OpenAPI schema should expose active /api/v1 endpoints'
    assert all(path.startswith('/api/v1/') for _, path in openapi_endpoints)

    doc_text = API_CONTRACT_PATH.read_text(encoding='utf-8')
    documented_list = _documented_active_endpoints(doc_text)
    documented_set = set(documented_list)

    assert len(documented_list) == len(documented_set), (
        'Duplicate endpoint rows found in docs/API_CONTRACT.md'
    )

    missing_in_doc = sorted(openapi_endpoints - documented_set)
    extra_in_doc = sorted(documented_set - openapi_endpoints)

    assert not missing_in_doc, (
        f'OpenAPI endpoints missing from docs/API_CONTRACT.md: {missing_in_doc}'
    )
    assert not extra_in_doc, (
        f'Endpoints documented in docs/API_CONTRACT.md but absent from OpenAPI: {extra_in_doc}'
    )


def test_retired_feedback_endpoint_absent_from_openapi_and_active_contract():
    openapi_endpoints = _openapi_endpoints()
    documented_endpoints = set(
        _documented_active_endpoints(API_CONTRACT_PATH.read_text(encoding='utf-8'))
    )

    assert all(not path.endswith('/feedback') for _, path in openapi_endpoints)
    assert all(not path.endswith('/feedback') for _, path in documented_endpoints)


def test_literature_settings_defaults_match_documentation():
    fields = LiteratureSettings.model_fields
    assert fields['timeout_seconds'].default == 370
    assert fields['engine'].default == 'agent'
    assert fields['agent_architecture'].default == 'single'

    doc_text = LITERATURE_QA_PATH.read_text(encoding='utf-8')
    assert '370' in doc_text and '600' in doc_text
    assert 'LITERATURE_ENGINE' in doc_text
    assert 'LITERATURE_AGENT_ARCHITECTURE' in doc_text
