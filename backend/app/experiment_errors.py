"""Safe field diagnostics: identifiers from the submitted AST, metadata from allowed views."""
import re
from difflib import get_close_matches
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope, Scope


def execution_diagnostic(sqlstate):
    errors={
        '42883':('operator_or_function_mismatch','运算符或函数参数类型不匹配；核对真实字段类型及支持函数，不要重复同一表达式。'),
        '42804':('datatype_mismatch','字段或表达式类型不匹配；按真实类型比较，不能凭猜测转换业务含义。'),
        '22P02':('invalid_input_value','输入值无法解释为目标字段类型；按目录中的真实类型和枚举重写条件。'),
        '22012':('division_by_zero','分母为0；仅当业务口径允许时用NULLIF(分母,0)表示不可计算，不可将结果伪造为0。'),
        '42803':('grouping_error','聚合与非聚合列不匹配；核对GROUP BY及目标统计粒度。'),
        '57014':('query_timeout_or_cancelled','查询被取消或超时；减少无关连接、先按目标粒度聚合，不要擅自缩小总体或改变筛选以得到答案。'),
        '55P03':('lock_timeout','等待锁失败；请稍后重试，不代表没有数据。'),
        '21000':('scalar_subquery_multiple_rows','标量子查询返回多行；核对唯一性或按真实问题聚合，不可随意LIMIT 1掩盖多行。'),
    }
    if sqlstate not in errors:return {}
    code,message=errors[sqlstate]
    return dict(error_code=code,message=message)


_IDENT = r'(?:"(?:[^"\n]|"")+"|[^\W\d][\w$]*)'
# Unquoted/qualified references after the keyword, e.g. column a.tensil_index / column t."x".
_KEYWORD_REF = re.compile(r'(?:\bcolumn(?:\s+reference)?|字段|列)\s*(' + _IDENT + r'(?:\.' + _IDENT + r')*)', re.I)
# Qualified references anywhere (localized messages may not use the English keyword).
_QUALIFIED_REF = re.compile(r'(?<![\w$".])(' + _IDENT + r'(?:\.' + _IDENT + r')+)')
_QUOTED = re.compile(r'"((?:[^"\n]|"")+)"')


def _parts(reference):
    parts = re.findall(_IDENT, reference)
    return [p[1:-1].replace('""', '"') if p.startswith('"') else p for p in parts]


def _references(message):
    """Candidate (qualifier, column) pairs from a PostgreSQL message, in message order.

    Candidates are untrusted: callers must intersect them with columns of the submitted AST.
    """
    found = []
    for pattern in (_KEYWORD_REF, _QUALIFIED_REF):
        for match in pattern.finditer(message):
            parts = _parts(match.group(1))
            if parts:
                found.append((match.start(1), parts[-2] if len(parts) > 1 else None, parts[-1]))
    for match in _QUOTED.finditer(message):
        token = match.group(1).replace('""', '"')
        found.append((match.start(1), None, token))
        if '.' in token:
            head, _, tail = token.rpartition('.')
            found.append((match.start(1), head, tail))
    return [(q, n) for _, q, n in sorted(found, key=lambda item: item[0])]


def field_diagnostic(error, query, schema):
    code={'42703':'undefined_column','42702':'ambiguous_column'}.get(error.sqlstate)
    if not code:return None
    tree=sqlglot.parse_one(query,read='postgres')
    columns=list(tree.find_all(exp.Column))
    # PostgreSQL normally names the offending column in message_primary, quoted
    # (column "x"), unquoted and qualified (column a.x) or mixed (column t."x").
    # Never return that raw message: accept only identifiers also present in AST.
    message=getattr(error.diag,'message_primary','') or ''
    matches=[]
    for qualifier,name in _references(message):
        matches=[c for c in columns if c.name==name and (qualifier is None or c.table==qualifier)]
        if matches:break
    if not matches:
        return dict(error_code=code,message='字段无法解析；请对照所选视图目录检查字段及别名。',diagnostic={'column_identified':False})
    name=matches[0].name
    scopes=[]
    for scope in traverse_scope(tree):
        if not any(c in matches for c in scope.columns):continue
        sources=[]
        for alias,source in scope.sources.items():
            if isinstance(source, exp.Table):
                sources.append(dict(alias=alias,view='fiber.'+source.name,
                    has_column=name in schema.get(source.name,[]),
                    similar_columns=get_close_matches(name,schema.get(source.name,[]),n=5,cutoff=.55)))
            elif isinstance(source,Scope):
                # Derived output may have aliases/wildcards; don't pretend to infer its schema.
                sources.append(dict(alias=alias,kind='derived_query',hint='检查子查询实际输出列及别名'))
        scopes.append(dict(sources=sources))
    return dict(error_code=code,
        message=('字段在当前查询中有歧义，请用正确的表别名限定。' if code=='ambiguous_column'
                 else '字段在当前查询作用域中不存在；检查字段拼写、所属视图或子查询输出。'),
        diagnostic=dict(requested_column=name,requested_qualifier=matches[0].table or None,
            candidate_scopes=scopes,available_in=['fiber.'+v for v,cs in sorted(schema.items()) if name in cs],
            hint='候选只说明真实字段归属，不是自动改写指令。按原问题选字段和视图，确认数据粒度；不要擅自放宽筛选。'))


def diagnose(error, query, connect, allowed):
    if error.sqlstate not in ('42703','42702'):return None
    # The failed transaction has already rolled back; use a fresh read-only connection.
    with connect() as db:
        rows=db.execute("SELECT table_name,column_name FROM information_schema.columns WHERE table_schema='fiber' AND table_name=ANY(%s) ORDER BY table_name,ordinal_position",(sorted(allowed),)).fetchall()
    schema={v:[] for v in allowed}
    for v,c in rows:schema[v].append(c)
    return field_diagnostic(error,query,schema)
