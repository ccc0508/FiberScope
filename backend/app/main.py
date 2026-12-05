from __future__ import annotations
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
from math import ceil
from pathlib import Path
import re
import threading
import time
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from psycopg import DataError, Error, sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout
from starlette.middleware.cors import CORSMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException
from .catalog import INDICATORS, NOTES, VIEWS
from .literature import router as literature_router
from .prediction import router as prediction_router
from .evaluation import router as evaluation_router

logger = logging.getLogger(__name__)
_CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f]')
_VALIDATION_HINTS = {
    'extra_forbidden': '不支持该参数',
    'missing': '为必填项',
    'json_invalid': '请求体 JSON 格式无效',
    'int_parsing': '需要整数',
    'int_type': '需要整数',
    'float_parsing': '需要有效数值',
    'float_type': '需要有效数值',
    'finite_number': '需要有限数值',
    'bool_parsing': '需要布尔值',
    'bool_type': '需要布尔值',
    'string_type': '需要字符串',
    'string_too_short': '长度过短',
    'string_too_long': '长度超出限制',
    'greater_than': '数值超出允许范围',
    'greater_than_equal': '数值超出允许范围',
    'less_than': '数值超出允许范围',
    'less_than_equal': '数值超出允许范围',
    'literal_error': '不在允许的取值范围内',
    'enum': '不在允许的取值范围内',
    'too_short': '数量过少',
    'too_long': '数量超出限制',
}


def _sanitize_text(text: str, limit: int = 120) -> str:
    return _CONTROL_CHARS.sub('', str(text)).strip()[:limit]


def _format_validation_errors(exc: RequestValidationError) -> tuple[str, list[dict[str, str]]]:
    details: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in exc.errors():
        err_type = str(item.get('type') or 'validation_error')
        loc = tuple(item.get('loc') or ())
        if err_type == 'json_invalid':
            field = 'body'
        else:
            parts = list(loc)
            if parts and parts[0] in ('query', 'body', 'path', 'header', 'cookie'):
                parts = parts[1:]
            field = '.'.join(_sanitize_text(p, 32) for p in parts if str(p) != '')[:64]
        if err_type == 'value_error':
            raw_msg = str(item.get('msg') or '')
            if raw_msg.startswith('Value error, '):
                raw_msg = raw_msg[len('Value error, '):]
            hint = _sanitize_text(raw_msg, 120) or '取值无效'
        else:
            hint = _VALIDATION_HINTS.get(err_type, '格式或取值无效')
        key = (field, hint)
        if key in seen:
            continue
        seen.add(key)
        entry = {'message': hint, 'type': err_type}
        if field:
            entry['field'] = field
        details.append(entry)
        if len(details) >= 5:
            break
    if not details:
        return '请求参数无效，请检查输入内容、筛选条件或分页设置。', []
    hints = [f"{item['field']} {item['message']}" if 'field' in item else item['message'] for item in details]
    return '请求参数无效：' + '；'.join(hints) + '。', details


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=Path(__file__).resolve().parents[1] / '.env', extra='ignore')
    pghost: str = '127.0.0.1'
    pgport: int = 5432
    pgdatabase: str = 'plant_fiber_db'
    pguser: Literal['fiber_app','fiber_reader'] = 'fiber_app'
    pgpassword: str = Field(default='', repr=False)
    cors_origins: list[str] = ['http://localhost:5173','http://127.0.0.1:5173']
    metadata_cache_seconds: float = Field(60, ge=0, le=3600)

    @field_validator('cors_origins')
    @classmethod
    def reject_wildcard_origins(cls, value: list[str]):
        # allow_credentials=True plus '*' would make Starlette reflect any Origin.
        for origin in value:
            if '*' in origin:
                raise ValueError('CORS_ORIGINS 不允许使用通配符 *，请列出明确的来源')
            if not origin.strip():
                raise ValueError('CORS_ORIGINS 不允许空来源')
        return value


class Params(BaseModel):
    model_config = ConfigDict(extra='forbid')
    page: int = Field(1, ge=1, le=100000)
    page_size: int = Field(50, ge=1, le=500)
    sample_type: Literal['softwood','hardwood','blend'] | None = None
    material_code: Literal['SW','HW'] | None = None
    canonical_code: str | None = Field(None, max_length=64)
    q: str | None = Field(None, max_length=100)
    block_code: list[str] = Field(default_factory=list, max_length=14)
    cycle_no: int | None = Field(None, ge=1, le=4)
    min_revolutions: int | None = Field(None, ge=0)
    max_revolutions: int | None = Field(None, ge=0)
    usage_type: Literal['experiment_sample','sample_component','fiber_measurement','paper_measurement','source_only'] | None = None
    file_name: str | None = Field(None, max_length=255)

    @field_validator('canonical_code', 'q', 'file_name')
    @classmethod
    def reject_nul_bytes(cls, value: str | None):
        if value is not None and '\x00' in value:
            raise ValueError('不能包含空字符')
        return value

    @model_validator(mode='after')
    def validate_values(self):
        if any(b not in [f'G{i:02}' for i in range(1,15)] for b in self.block_code):
            raise ValueError('数据块必须为 G01—G14')
        if self.min_revolutions is not None and self.max_revolutions is not None and self.min_revolutions > self.max_revolutions:
            raise ValueError('最小转数不能超过最大转数')
        return self


def build_query(endpoint: str, params: Params):
    spec = VIEWS[endpoint]
    clauses, values = [], []
    for key, value in params.model_dump(exclude_unset=True).items():
        if key in ('page','page_size') or value is None or value == []:
            continue
        if key not in spec.filters:
            raise HTTPException(422, f'此接口不支持筛选字段：{key}')
        if key == 'q':
            escaped = value.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')
            clauses.append(sql.SQL("(canonical_code ILIKE %s OR display_name ILIKE %s)"))
            values.extend([f'%{escaped}%'] * 2)
        elif key == 'block_code':
            clauses.append(sql.SQL('block_code = ANY(%s)'))
            values.append(value)
        elif key in ('min_revolutions','max_revolutions'):
            clauses.append(sql.SQL('beating_revolutions {} %s').format(sql.SQL('>=' if key=='min_revolutions' else '<=')))
            values.append(value)
        else:
            clauses.append(sql.SQL('{} = %s').format(sql.Identifier(key)))
            values.append(value)
    where = sql.SQL(' WHERE ') + sql.SQL(' AND ').join(clauses) if clauses else sql.SQL('')
    table = sql.Identifier('fiber', spec.view)
    count = sql.SQL('SELECT count(*) AS total FROM {}{}').format(table, where)
    order = sql.SQL(', ').join(sql.Identifier(x) for x in spec.order)
    query = sql.SQL('SELECT * FROM {}{} ORDER BY {} LIMIT %s OFFSET %s').format(table,where,order)
    return count, query, values


def create_app(settings: Settings | None = None):
    config = settings or Settings()
    pool = ConnectionPool('', kwargs=dict(host=config.pghost, port=config.pgport, dbname=config.pgdatabase,
        user=config.pguser, password=config.pgpassword, row_factory=dict_row, connect_timeout=3,
        options='-c default_transaction_read_only=on -c statement_timeout=10000 -c timezone=Asia/Shanghai'),
        min_size=0, max_size=10, timeout=4, open=False)

    @asynccontextmanager
    async def lifespan(app):
        pool.open()
        yield
        pool.close()

    app = FastAPI(title='植物纤维数据分析 API', version='1.0.0', lifespan=lifespan)
    app.state.pool = pool
    app.add_middleware(CORSMiddleware, allow_origins=config.cors_origins, allow_credentials=True, allow_methods=['GET','POST'],
        allow_headers=['Accept','Content-Type','Authorization'], expose_headers=['X-Request-ID'])
    from .qa_tracing import QATraceMiddleware
    app.add_middleware(QATraceMiddleware)
    app.include_router(literature_router(allowed_origins=config.cors_origins))
    app.include_router(prediction_router)
    app.include_router(evaluation_router())

    @app.middleware('http')
    async def request_id(request, call_next):
        request.state.request_id = uuid4().hex
        response = await call_next(request)
        response.headers['X-Request-ID'] = request.state.request_id
        return response

    def failure(request, status, code, message, *, headers=None, details=None, trace_id=None):
        trace_id = trace_id or getattr(request.state, 'request_id', None) or uuid4().hex
        merged_headers = {k: v for k, v in (headers or {}).items() if k.lower() != 'x-request-id'}
        merged_headers['X-Request-ID'] = trace_id
        body = {'code': code, 'message': message, 'request_id': trace_id}
        if details:
            body['details'] = details
        return JSONResponse(status_code=status, content={'error': body}, headers=merged_headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        message, details = _format_validation_errors(exc)
        return failure(request, 422, 'INVALID_QUERY', message, details=details)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return failure(
            request,
            exc.status_code,
            'INVALID_QUERY' if exc.status_code == 422 else 'HTTP_ERROR',
            str(exc.detail),
            headers=exc.headers,
        )

    @app.exception_handler(DataError)
    async def data_error(request, exc):
        trace_id = getattr(request.state, 'request_id', None) or uuid4().hex
        logger.warning(
            'Database data error request_id=%s method=%s path=%s error_type=%s',
            trace_id, request.method, request.url.path, type(exc).__name__,
            extra={'request_id': trace_id, 'method': request.method, 'path': request.url.path, 'error_type': type(exc).__name__},
        )
        return failure(request, 422, 'INVALID_QUERY', '请求参数无效，请检查输入内容、筛选条件或分页设置。', trace_id=trace_id)

    @app.exception_handler(PoolTimeout)
    @app.exception_handler(Error)
    async def database_error(request, exc):
        if isinstance(exc, DataError):
            return await data_error(request, exc)
        trace_id = getattr(request.state, 'request_id', None) or uuid4().hex
        logger.error(
            'Database error request_id=%s method=%s path=%s error_type=%s',
            trace_id, request.method, request.url.path, type(exc).__name__,
            exc_info=exc,
            extra={'request_id': trace_id, 'method': request.method, 'path': request.url.path, 'error_type': type(exc).__name__},
        )
        return failure(request, 503, 'DATABASE_UNAVAILABLE', '数据库暂时不可用，请稍后重试或联系管理员。', trace_id=trace_id)

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        trace_id = getattr(request.state, 'request_id', None) or uuid4().hex
        logger.error(
            'Unexpected error request_id=%s method=%s path=%s error_type=%s',
            trace_id, request.method, request.url.path, type(exc).__name__,
            exc_info=exc,
            extra={'request_id': trace_id, 'method': request.method, 'path': request.url.path, 'error_type': type(exc).__name__},
        )
        return failure(request, 500, 'INTERNAL_ERROR', '服务暂时出现问题，请凭请求编号联系管理员。', trace_id=trace_id)

    @app.get('/api/v1/health')
    def health():
        with pool.connection() as conn:
            conn.execute('SELECT 1').fetchone()
        return {'status':'ok','database':'connected','checked_at':datetime.now(timezone.utc).isoformat()}

    # Per-app cache: separate create_app() instances (e.g. tests) never share entries.
    metadata_cache: dict = {'expires': 0.0, 'value': None}
    metadata_lock = threading.Lock()
    app.state.metadata_cache = metadata_cache

    def load_metadata():
        view_names = [s.view for s in VIEWS.values()]
        with pool.connection() as conn:
            # All counts, blocks and columns come from one consistent snapshot.
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            counts = {name:conn.execute(sql.SQL('SELECT count(*) AS n FROM {}').format(sql.Identifier('fiber',s.view))).fetchone()['n'] for name,s in VIEWS.items()}
            counts['sources'] = conn.execute('SELECT count(DISTINCT source_id) AS n FROM fiber.v_data_lineage').fetchone()['n']
            blocks = conn.execute('SELECT DISTINCT block_code, block_name, block_order, raw_material_grade, condition_label, metadata_status FROM fiber.v_recycled_cycle_summary ORDER BY block_order').fetchall()
            rows = conn.execute('SELECT table_name, column_name FROM information_schema.columns '
                                'WHERE table_schema=%s AND table_name = ANY(%s) ORDER BY table_name, ordinal_position',
                                ('fiber', view_names)).fetchall()
        by_view: dict[str, list[str]] = {view: [] for view in view_names}
        for row in rows:
            by_view.setdefault(row['table_name'], []).append(row['column_name'])
        return {'indicators':INDICATORS,'notes':NOTES,'counts':counts,'blocks':blocks,
                'views':{name:{'view':s.view,'columns':list(by_view[s.view]),'sort':s.order,'filters':s.filters,'baseline':s.expected} for name,s in VIEWS.items()},
                'sample_types':{'softwood':'针叶木浆','hardwood':'阔叶木浆','blend':'针阔复配'}}

    @app.get('/api/v1/metadata')
    def metadata():
        ttl = config.metadata_cache_seconds
        # One loader at a time; concurrent cold requests wait and reuse its result.
        with metadata_lock:
            now = time.monotonic()
            if ttl > 0 and metadata_cache['value'] is not None and now < metadata_cache['expires']:
                return metadata_cache['value']
            value = jsonable_encoder(load_metadata())
            if ttl > 0:
                metadata_cache.update(value=value, expires=time.monotonic() + ttl)
            return value

    def register(endpoint):
        spec = VIEWS[endpoint]

        def listing(params: Annotated[Params, Query()]):
            count, query, values = build_query(endpoint, params)
            with pool.connection() as conn:
                # Count and page use one consistent snapshot even if an importer commits meanwhile.
                conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                total = conn.execute(count, values).fetchone()['total']
                rows = conn.execute(query, [*values,params.page_size,(params.page-1)*params.page_size]).fetchall()
            return jsonable_encoder({'data':rows,'pagination':{'page':params.page,'page_size':params.page_size,
                'total':total,'total_pages':ceil(total/params.page_size)},'meta':{'view':f'fiber.{spec.view}',
                'indicators':[i for i in INDICATORS if spec.scope in i['scope']], 'notes':NOTES}})
        app.get('/api/v1/'+endpoint, name=endpoint.replace('/','_'))(listing)

    for endpoint in VIEWS:
        register(endpoint)
    return app


app = create_app()
