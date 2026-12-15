"""Citation identities come from typed successful tool outputs, never prose."""
from collections import Counter
import re
import unicodedata

LITERATURE_CITATION_KINDS = {'source_text', 'source_image'}
CITABLE_KINDS = LITERATURE_CITATION_KINDS | {'experiment_query', 'calculation'}
# Includes malformed public formats and accidental internal IDs for validation.
REFERENCE_TOKEN = re.compile(r'\[\s*(?:\d[\d\s,，、;；\-–—]*|T\d+|txt_[a-fA-F0-9]+)\s*\]')
_CANONICAL_REF = re.compile(r'\[[1-9][0-9]*\]')
_FULLWIDTH_BRACKET_REF = re.compile(r'[［\[]([1-9１-９][0-9０-９]*)[］\]]')
_ZERO_INTERVAL = re.compile(r'^\[\s*0\s*[,，\-–—]\s*[1-9]\d*\s*\]$')
_YEAR_RANGE = re.compile(r'^\[\s*(?:19|20)\d{2}\s*[\-–—]\s*(?:19|20)\d{2}\s*\]$')
_NON_CANONICAL_FORMAT_HINT = (
    'Use plain ASCII half-width brackets [n] with ASCII digits and no spaces or invisible characters '
    '(e.g. [1][2], never fullwidth ［1］ or spaced [ 1 ]).'
)


def normalize_fullwidth_citations(answer, allowed):
    """Canonicalize Chinese fullwidth bracket/digit citations whose [n] ID is already allowed.

    Unknown ref numbers, grouped/range tokens, spaces, and Unicode Cf/control obfuscations
    are left untouched so strict validation still rejects them.
    """
    if not isinstance(answer, str) or not answer or not allowed:
        return answer, 0
    allowed_set = set(allowed)
    replaced = 0

    def _replace(match):
        nonlocal replaced
        token = match.group(0)
        if _CANONICAL_REF.fullmatch(token):
            return token
        canonical = '[' + unicodedata.normalize('NFKC', match.group(1)) + ']'
        if canonical in allowed_set:
            replaced += 1
            return canonical
        return token

    return _FULLWIDTH_BRACKET_REF.sub(_replace, answer), replaced


def _extract_reference_tokens(text):
    tokens = []
    for match in REFERENCE_TOKEN.finditer(text):
        token = match.group(0)
        if _ZERO_INTERVAL.fullmatch(token) or _YEAR_RANGE.fullmatch(token):
            continue
        start = match.start()
        if (token == '[0]' and start > 0
                and text[start - 1].isascii() and (text[start - 1].isalnum() or text[start - 1] == '_')):
            continue
        tokens.append(token)
    return tokens


def citation_records(tool, response):
    if response.get('status') != 'completed':
        return []
    result = response.get('result', {})
    # Calculation types are retained here only for already recorded tool results.
    kind = {'search_literature': 'source_text', 'read_section': 'source_text',
        'read_table': 'source_text', 'view_image': 'source_image',
        'query_experiment_data': 'experiment_query', 'calculate_change': 'calculation', 'convert_units':'calculation'}.get(tool)
    if not kind:
        return []
    if tool == 'search_literature':
        entries = result.get('evidence', [])
    elif tool == 'read_section':
        entries = result.get('sources', [])
    elif tool == 'read_table':
        entries = [result.get('table', {})]
    else:
        entries = [result]
    return [dict(ref=e['ref'], kind=kind, citable=True) for e in entries
        if re.fullmatch(r'\[[1-9][0-9]*\]', str(e.get('ref', '')))]


def invalid_references(answer, allowed):
    # Also catch grouped/range citations, accidental internal IDs, and
    # Unicode Cf / NFKC obfuscated brackets. The public format is one canonical
    # ASCII numeric reference per bracket: [1][2], never [1,2] or [T15].
    allowed_set = set(allowed)
    raw_tokens = _extract_reference_tokens(answer)
    stripped = ''.join(ch for ch in answer if unicodedata.category(ch) != 'Cf')
    normalized = unicodedata.normalize('NFKC', stripped)
    stripped_tokens = _extract_reference_tokens(stripped)
    normalized_tokens = _extract_reference_tokens(normalized)

    invalid = set(raw_tokens) - allowed_set
    invalid.update(set(stripped_tokens) - allowed_set)
    invalid.update(set(normalized_tokens) - allowed_set)

    raw_counts = Counter(raw_tokens)
    for view_tokens in (stripped_tokens, normalized_tokens):
        view_counts = Counter(view_tokens)
        for token, count in view_counts.items():
            if count > raw_counts[token]:
                invalid.add(token)
    return sorted(invalid)


def answer_citation_issues(answer, delivered_refs, coverage_report):
    """Check reference identities and the complete absence of inline literature refs."""
    issues = {}
    invalid = invalid_references(answer, delivered_refs)
    if invalid:
        issues['invalid_refs'] = invalid
        non_canonical = sorted(ref for ref in invalid if re.sub(r'\s+', '', ref) in delivered_refs)
        if non_canonical:
            issues['non_canonical_format_refs'] = non_canonical
            issues['format_hint'] = _NON_CANONICAL_FORMAT_HINT
    if not answer.strip() or not coverage_report:
        return issues

    literature_refs = {ref for ref, record in delivered_refs.items()
                       if record['kind'] in LITERATURE_CITATION_KINDS}
    # The checklist must claim a literature finding backed by a paper source
    # actually delivered to the model. A lookup alone does not require citing.
    if literature_refs and not literature_refs.intersection(_CANONICAL_REF.findall(answer)):
        for item in coverage_report['items']:
            if (item['requirement']['role'] == 'literature'
                    and item['status'] in ('verified', 'partial')
                    and literature_refs.intersection(item['reported']['refs'])):
                issues['missing_literature_citations'] = True
                break
    return issues
