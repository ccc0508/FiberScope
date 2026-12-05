"""Conservative, positional output units; never infer units from output aliases."""
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope
from app.experiment_directory import column_info

# Numeric representation conversions keep the physical dimension of the value.
UNIT_PRESERVING_CASTS = {'DECIMAL', 'BIGDECIMAL', 'DOUBLE', 'FLOAT'}
# Unit-preserving window functions: value of the window function has the same
# dimension as its argument (aggregates or row-offset/value lookups).
UNIT_PRESERVING_AGGREGATES = (exp.Avg, exp.Sum, exp.Min, exp.Max)
UNIT_PRESERVING_WINDOW_VALUES = (exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue, exp.NthValue)


def _unit_key(info):
    return info.get('unit'), info.get('unit_status')


def merge_union(left, right, unknown):
    """Merge same-position outputs of UNION ALL branches by (unit, unit_status)."""
    sources = list(dict.fromkeys(left.get('source_columns', []) + right.get('source_columns', [])))
    if _unit_key(left) != _unit_key(right):
        conflict = dict(unknown,
            description='UNION ALL各分支同位置列的单位或单位状态不一致，合并列单位未知；请分别核对各分支来源字段',
            unit_conflict=[dict(unit=left.get('unit'), unit_status=left.get('unit_status')),
                           dict(unit=right.get('unit'), unit_status=right.get('unit_status'))])
        if sources:
            conflict['source_columns'] = sources
        return conflict
    merged = {}
    for key in dict.fromkeys([*left, *right]):
        if key == 'source_columns':
            continue
        if key == 'unit_conflict':
            merged[key] = left.get(key, []) + [c for c in right.get(key, []) if c not in left.get(key, [])]
            continue
        a, b = left.get(key), right.get(key)
        if a == b:
            merged[key] = a
        elif key in ('description', 'unit_note'):
            merged[key] = ' | '.join(dict.fromkeys(v for v in (a, b) if v))
        # Other differing attributes (e.g. SQL type) are dropped rather than guessed.
    if sources:
        merged['source_columns'] = sources
    return merged


def output_metadata(query, columns, schema_rows):
    unknown = dict(unit=None, unit_status='unconfirmed',
        description='表达式单位无法可靠推断，请核对计算定义；不要按别名猜测单位')
    fallback = [dict(unknown, position=i, name=name) for i, name in enumerate(columns)]
    schema = {}
    for view, name, kind in schema_rows:
        schema.setdefault(view, {})[name] = kind
    try:
        tree = qualify(sqlglot.parse_one(query, read='postgres'), dialect='postgres',
            schema={'fiber': schema}, quote_identifiers=False)
        outputs = {}

        def resolve(node, scope):
            if isinstance(node, (exp.Alias, exp.Paren)):
                return resolve(node.this, scope)
            # PostgreSQL rendering inserts a DECIMAL cast around AVG for ROUND.
            # Numeric representation conversion preserves physical dimensions.
            if isinstance(node, exp.Cast) and isinstance(node.args.get('to'), exp.DataType) \
                    and node.args['to'].this.name in UNIT_PRESERVING_CASTS:
                return resolve(node.this, scope)
            # AVG(DISTINCT col)/SUM(DISTINCT col): DISTINCT changes the multiset, not the unit.
            if isinstance(node, exp.Distinct):
                if len(node.expressions) == 1:
                    return resolve(node.expressions[0], scope)
                return dict(unknown)
            if isinstance(node, exp.Window):
                inner = node.this
                if isinstance(inner, UNIT_PRESERVING_AGGREGATES):
                    info = resolve(inner, scope)
                    return dict(info, description=f'{info["description"]} OVER(...)')
                if isinstance(inner, exp.Count):
                    return resolve(inner, scope)
                if isinstance(inner, UNIT_PRESERVING_WINDOW_VALUES):
                    info = resolve(inner.this, scope)
                    default = inner.args.get('default')
                    # A LAG/LEAD fallback value must carry the same unit, else the column is mixed.
                    if default is not None and not isinstance(default, exp.Null) \
                            and _unit_key(resolve(default, scope)) != _unit_key(info):
                        return dict(unknown)
                    return dict(info, description=f'{inner.key.upper()}({info["description"]}) OVER(...)')
                # Ranking/numbering and other window results are not physical quantities of the input.
                return dict(unknown)
            if isinstance(node, exp.Column):
                source = scope.sources.get(node.table)
                if isinstance(source, exp.Table) and node.name in schema.get(source.name, {}):
                    info = column_info(source.name, node.name, schema[source.name][node.name])
                    info.pop('name', None)
                    info.setdefault('unit', None)
                    info.setdefault('unit_status', 'confirmed' if info['unit'] else 'not_applicable')
                    if info.get('semantic_status') == 'unconfirmed':
                        info['unit_status'] = 'unconfirmed'
                    info['source_columns'] = [f'fiber.{source.name}.{node.name}']
                    if info['unit'] == '%':
                        info['unit_note'] = '源字段按百分数存储，例如10表示10%，不是0.10；聚合值不保证在0—100范围内。'
                    return info
                if isinstance(source, Scope):
                    matches = [value for name, value in outputs.get(id(source), []) if name == node.name]
                    if len(matches) == 1:
                        return dict(matches[0])
                return dict(unknown)
            if isinstance(node, exp.Count):
                return dict(unit='个', unit_status='confirmed', description='SQL计数结果；计数对象由表达式与连接后的行粒度决定，不自动等同样本数')
            if isinstance(node, (exp.Avg, exp.Sum, exp.Min, exp.Max, exp.Round, exp.Abs, exp.Neg)):
                info = resolve(node.this, scope)
                return dict(info, description=f'{node.key.upper()}({info["description"]})')
            # Arithmetic, COALESCE, literals and scalar subqueries remain explicit unknowns.
            return dict(unknown)

        scopes = list(traverse_scope(tree))
        for scope in scopes:
            if isinstance(scope.expression, exp.Union):
                left, right = (outputs[id(branch)] for branch in scope.set_operation_scopes)
                # Output labels come from the first branch, but (unit, unit_status)
                # must agree at the same position in both branches.
                outputs[id(scope)] = [
                    (name, merge_union(info, other, unknown))
                    for (name, info), (_, other) in zip(left, right, strict=True)
                ]
            else:
                outputs[id(scope)] = [(projection.alias_or_name, resolve(projection, scope))
                    for projection in scope.expression.selects]
        values = outputs[id(scopes[-1])]
        if len(values) != len(columns):
            return fallback
        return [dict(info, position=i, name=columns[i]) for i, (_, info) in enumerate(values)]
    except (sqlglot.errors.SqlglotError, KeyError, ValueError, IndexError):
        # Metadata uncertainty must not turn a successful SQL result into a failure.
        return fallback


def describe_outputs(db, query, columns, views):
    rows = db.execute("SELECT table_name,column_name,data_type FROM information_schema.columns "
        "WHERE table_schema='fiber' AND table_name=ANY(%s) ORDER BY table_name,ordinal_position", (views,)).fetchall()
    return output_metadata(query, columns, rows)
