from literature_rag.stage_trace import stage as trace_stage, records as trace_records
"""Read-only PostgreSQL queries over the allowlisted analysis views."""
import json
import math
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4
import psycopg
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import traverse_scope
from app.catalog import VIEWS
from app.experiment_preflight import preflight, QueryPlanRejected


class UnsupportedSQL(ValueError):
    def __init__(self,nodes):
        self.nodes=nodes
        super().__init__('Unsupported SQL nodes: '+', '.join(nodes)+'. Use the supported syntax in describe_experiment_data.')

ALLOWED = {v.view for v in VIEWS.values()}
# Every nested node and physical relation is checked, not just the outer SELECT.
NODES = set('select from table identifier column star alias tablealias literal null boolean where and or not paren eq neq gt gte lt lte is in between like ilike order ordered group having distinct limit offset add sub mul div neg count sum avg min max round abs coalesce nullif'.split())
NODES.update('join subquery exists any all tuple lateral dpipe'.split())
NODES.update('union with cte case if cast datatype datatypeparam window windowspec'.split())
NODES.update('rownumber rank denserank percentrank cumedist ntile lag lead firstvalue lastvalue nthvalue'.split())
CAST_TYPES = set(
    'SMALLINT INT BIGINT DECIMAL FLOAT DOUBLE TEXT CHAR VARCHAR BOOLEAN DATE TIME TIMETZ '
    'TIMESTAMP TIMESTAMPTZ INTERVAL UUID'.split()
)
MAX_CHAR_LENGTH = 1000
MAX_DPIPE_DEPTH = 8
MAX_DPIPE_COUNT = 12
MAX_ROWS = 100
MAX_RESULT_CHARS = 24000
MAX_NON_FINITE_REPORTED = 20
NON_FINITE_NOTICE = ('结果含NaN/Infinity等非有限数值，JSON无法表示，已替换为null并在non_finite_values中标注位置；'
    '这些null不是SQL NULL，也不是0，常见于浮点运算或源数据异常，请核对计算口径。')


def _non_finite_label(value):
    if isinstance(value, float):
        if math.isfinite(value):return None
    elif isinstance(value, Decimal):
        if value.is_finite():return None
    else:
        return None
    if value != value:return 'NaN'
    return 'Infinity' if value > 0 else '-Infinity'


def finite_json(value, found, path=()):
    """Replace NaN/±Infinity (forbidden by encode's allow_nan=False) with None, recording each path."""
    label = _non_finite_label(value)
    if label:
        found.append((path, label))
        return None
    if isinstance(value, (list, tuple)):
        return [finite_json(item, found, path + (i,)) for i, item in enumerate(value)]
    if isinstance(value, dict):
        return {key: finite_json(item, found, path + (key,)) for key, item in value.items()}
    return value


def _max_dpipe_depth(tree):
    def depth(node):
        child_depth = max((depth(child) for child in node.iter_expressions()), default=0)
        return child_depth + (1 if isinstance(node, exp.DPipe) else 0)
    return depth(tree)


def physical_tables(tree):
    """Resolve unqualified CTE references according to their lexical scope."""
    cte_references = {
        id(node)
        for scope in traverse_scope(tree)
        for _, (node, source) in scope.selected_sources.items()
        if isinstance(node, exp.Table) and not (node.db or node.catalog)
        and node.name in scope.cte_sources and source is scope.cte_sources[node.name]
    }
    return [table for table in tree.find_all(exp.Table) if id(table) not in cte_references]


def validate_sql(text):
    if not isinstance(text, str) or not 1 <= len(text) <= 8000:
        raise ValueError('SQL must contain 1–8000 characters')
    trees = sqlglot.parse(text, read='postgres')
    if len(trees) != 1:
        raise ValueError('Each call must contain exactly one SQL statement')
    if not isinstance(trees[0], (exp.Select, exp.Union)):
        raise ValueError('Only read-only SELECT queries are allowed')
    tree = normalize_identifiers(trees[0], dialect='postgres')
    unsupported=sorted({n.key for n in tree.walk() if n.key not in NODES})
    if unsupported:raise UnsupportedSQL(unsupported)
    if any(union.args.get('distinct') is not False or union.args.get('by_name')
           for union in tree.find_all(exp.Union)):
        raise ValueError('Only UNION ALL is supported for combining query results')
    if any(node.args.get('recursive') for node in tree.find_all(exp.With)):
        raise ValueError('WITH RECURSIVE is not supported')
    if any(node.this.value not in CAST_TYPES or node.args.get('kind')
           for node in tree.find_all(exp.DataType)):
        raise ValueError('CAST targets must be allowlisted built-in PostgreSQL scalar types')
    for node in tree.find_all(exp.DataType):
        if node.this.value in ('CHAR', 'VARCHAR') and node.expressions:
            if len(node.expressions) != 1:
                raise ValueError(f'CHAR/VARCHAR length must be an integer between 1 and {MAX_CHAR_LENGTH}')
            param = node.expressions[0]
            if (not isinstance(param, exp.DataTypeParam)
                    or not isinstance(param.this, exp.Literal)
                    or not param.this.is_int
                    or not 1 <= int(param.this.this) <= MAX_CHAR_LENGTH):
                raise ValueError(f'CHAR/VARCHAR length must be an integer between 1 and {MAX_CHAR_LENGTH}')
    dpipes = list(tree.find_all(exp.DPipe))
    if len(dpipes) > MAX_DPIPE_COUNT or (dpipes and _max_dpipe_depth(tree) > MAX_DPIPE_DEPTH):
        raise ValueError(
            f'String concatenation (||) nesting depth must be at most {MAX_DPIPE_DEPTH} '
            f'and total count at most {MAX_DPIPE_COUNT}'
        )
    tables = physical_tables(tree) if tree.find(exp.With) else list(tree.find_all(exp.Table))
    if not tables:
        raise ValueError('This SELECT has no source view. Replace the placeholder with a query over an allowed fiber analysis view, using fields from describe_experiment_data')
    if any(t.db not in ('', 'fiber') or t.catalog or t.name not in ALLOWED for t in tables):
        raise ValueError('Every relation, including inside subqueries, must be an allowed fiber analysis view; call describe_experiment_data')
    for table in tables:
        table.set('db', exp.to_identifier('fiber'))
    for node in tree.find_all(exp.Limit, exp.Offset):
        value = node.expression
        if not isinstance(value, exp.Literal) or not value.is_int or not 0 <= int(value.this) <= 10000:
            raise ValueError('LIMIT/OFFSET must be an integer between 0 and 10000')
    # Execute regenerated AST, never the unchecked original SQL text.
    return tree.sql(dialect='postgres', comments=False), sorted({t.name for t in tables})


def connect():
    from app.settings import Settings
    s = Settings()
    return psycopg.connect(host=s.pghost, port=s.pgport, dbname=s.pgdatabase,
        user=s.pguser, password=s.pgpassword, connect_timeout=3,
        options='-c default_transaction_read_only=on -c statement_timeout=5000 -c lock_timeout=1000 -c search_path=pg_catalog')


def execute(request, run_id, store):
    from literature_rag.application.tools import INPUT, encode
    record = dict(call_id=str(uuid4()), run_id=run_id, status='started',
        started_at=datetime.now(timezone.utc).isoformat(), input=request)
    store.save(record)
    normalized = None
    stage='validation'
    try:
        with trace_stage('sql.validation') as trace:
            p = INPUT.validate_python(request)
            normalized, view = validate_sql(p.sql) if p.tool == 'query_experiment_data' else (None, None)
            if p.tool == 'describe_experiment_data':
                # Reject unknown view names before connecting, so later ValueErrors are not user input errors.
                from app.experiment_directory import selection
                selection(p.views)
            trace.update(sql=normalized, views=view)
        # Advance the stage before touching the database so connection/catalog
        # failures are never reported as validation failures.
        stage='connection'
        with trace_stage('sql.connection'):
            connection = connect()
        with connection as db:
            with trace_stage('sql.transaction_setup'):
                db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            if p.tool == 'describe_experiment_data':
                from app.experiment_directory import describe
                stage='describe'
                with trace_stage('sql.describe', views=p.views):
                    non_finite=[]
                    result = json.loads(encode(finite_json(describe(db, p.views), non_finite)))
                if non_finite:
                    result['non_finite_count']=len(non_finite)
                    result['non_finite_notice']=NON_FINITE_NOTICE.replace('并在non_finite_values中标注位置','')
            else:
                stage='explain'
                with trace_stage('sql.explain', sql=normalized) as trace:
                    plan=preflight(db,normalized)
                    trace.update(plan)
                stage='execute'
                data=[]; size=0; fetched_rows=0; truncated=False
                non_finite=[]; has_sql_null=False
                with db.cursor(name='agent_experiment_rows') as cur:
                    with trace_stage('sql.execute', sql=normalized):
                        cur.execute(normalized)
                    with trace_stage('sql.fetch', limit=MAX_ROWS + 1, max_chars=MAX_RESULT_CHARS) as trace:
                        for _ in range(MAX_ROWS + 1):
                            row=cur.fetchone()
                            if row is None:
                                break
                            fetched_rows += 1
                            if fetched_rows > MAX_ROWS:
                                truncated=True
                                break
                            row_non_finite=[]
                            encoded_row=encode(finite_json(list(row), row_non_finite))
                            size += len(encoded_row)
                            if size > MAX_RESULT_CHARS:
                                truncated=True
                                break
                            non_finite.extend((len(data), path, label) for path, label in row_non_finite)
                            has_sql_null = has_sql_null or any(value is None for value in row)
                            data.append(json.loads(encoded_row))
                        trace['fetched_rows']=fetched_rows
                    columns=[c.name for c in (cur.description or ())]
                with trace_stage('sql.result_processing') as trace:
                    trace.update(returned_rows=len(data), truncated=truncated, serialized_chars=size,
                        non_finite_values=len(non_finite))
                views=['fiber.'+name for name in view]
                from app.experiment_result_metadata import describe_outputs
                with trace_stage('sql.output_metadata', columns=columns):
                    column_metadata=describe_outputs(db,normalized,columns,view)
                result=dict(sql=normalized, view=', '.join(views), views=views, columns=columns, rows=data,
                    column_metadata=column_metadata,
                    preflight=plan,
                    row_count=len(data), truncated=truncated, row_limit=MAX_ROWS,
                    queried_at=datetime.now(timezone.utc).isoformat(),
                    notice='Database result snapshot, not paper text. Decimal values may be strings. Missing values are null. A truncated result cannot support population-wide conclusions; use SQL aggregates.')
                result['result_state']='truncated' if truncated else 'empty' if not data else 'rows_returned'
                if truncated:result['result_notice']='仅返回部分行，不可据此计算总体统计；保持原筛选条件在SQL中聚合。'
                elif not data:result['result_notice']='当前精确筛选未匹配记录；不代表整个数据库无相关数据，不得自动放宽条件。'
                if has_sql_null:
                    result['null_notice']='结果含NULL，不等于0。空集聚合可能返回一行NULL，不能把返回一行当成存在一个观测。'
                if non_finite:
                    result['non_finite_count']=len(non_finite)
                    result['non_finite_values']=[
                        dict(row=row_index, position=path[0],
                             column=columns[path[0]] if path[0] < len(columns) else None,
                             **({'element_path': list(path[1:])} if len(path) > 1 else {}), value=label)
                        for row_index, path, label in non_finite[:MAX_NON_FINITE_REPORTED]]
                    result['non_finite_notice']=NON_FINITE_NOTICE
        record.update(status='completed',result=result,internal_steps=trace_records())
        store.complete(record)
        return dict(call_id=record['call_id'],status='completed',result=record['result'])
    except QueryPlanRejected as error:
        record.update(status='failed',error_code='query_plan_rejected',message=str(error),diagnostic=dict(preflight=error.summary))
    except UnsupportedSQL as error:
        record.update(status='failed',error_code='unsupported_sql',message=str(error),diagnostic=dict(unsupported_nodes=error.nodes))
    except (ValueError, sqlglot.errors.SqlglotError) as error:
        if stage=='validation':
            record.update(status='failed',error_code='invalid_query',message=str(error)[:1000])
        elif stage in ('execute','describe'):
            # Post-query conversion problems (e.g. undecodable values) are not SQL input errors.
            record.update(status='failed',error_code='result_processing_failed',
                message='Query result could not be converted to a safe JSON snapshot; no raw details are exposed.')
        else:
            record.update(status='failed',error_code='query_execution_failed',message='Experimental data tool unavailable; no raw infrastructure details are exposed.')
    except psycopg.Error as error:
        record.update(status='failed',error_code='database_query_failed',sqlstate=error.sqlstate,
            message='Query failed or timed out. Check columns with describe_experiment_data, simplify SQL and retry. Raw database errors are not exposed.')
        from app.experiment_errors import execution_diagnostic
        record.update(execution_diagnostic(error.sqlstate))
        if normalized:
            try:
                from app.experiment_errors import diagnose
                diagnostic=diagnose(error,normalized,connect,ALLOWED)
                if diagnostic:record.update(diagnostic)
            except Exception:
                # Diagnostic failure must not hide the original failure or leak credentials.
                record['diagnostic_status']='unavailable'
    except Exception:
        record.update(status='failed',error_code='query_execution_failed',message='Experimental data tool unavailable; no raw infrastructure details are exposed.')
    record['internal_steps']=trace_records()
    record['failure_stage']=stage
    store.save(record)
    return {k:record[k] for k in ('call_id','status','error_code','message','sqlstate','diagnostic','diagnostic_status','failure_stage') if k in record}
