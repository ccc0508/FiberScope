"""One bounded inference process; no database credentials or raw provider errors in output."""
import json
import os
import sys
from pathlib import Path

# Executed with -I; import only the checked-in core, never the old project.
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ['ANONYMIZED_TELEMETRY'] = 'False'


# Direct reads resolve existing IDs. Only semantic search needs vector clients.
CATALOG_ONLY_TOOLS = frozenset({'list_sections', 'read_section', 'list_papers', 'find_documents', 'find_table'})
IMAGE_TOOLS = frozenset({'find_figure', 'view_image'})
REQUEST_TIMEOUT_DEFAULT = 370
REQUEST_TIMEOUT_MAX = 600  # Matches LiteratureSettings.timeout_seconds (5..600).


def sidecar_needs(body):
    """Return (tables, visual) where visual is 'full', 'assets' or None."""
    tool_call = body.get('tool_call')
    tool = tool_call.get('tool') if isinstance(tool_call, dict) else None
    if 'assemble_scoped_search' in body or tool_call is None:
        return True, 'full'
    if tool in CATALOG_ONLY_TOOLS:
        return False, None
    if tool == 'read_table' or tool in IMAGE_TOOLS:
        return False, 'assets'
    return True, 'full'


def request_budget(body):
    budget = body.get('request_timeout_seconds', REQUEST_TIMEOUT_DEFAULT)
    return budget if type(budget) is int and 5 <= budget <= REQUEST_TIMEOUT_MAX else REQUEST_TIMEOUT_DEFAULT


def _search_clients(settings, root):
    from literature_rag.adapters.chroma.vector_store import ChromaVectorStore
    if settings.embedding_provider == 'dashscope':
        from literature_rag.adapters.providers.dashscope import DashScopeEmbedder as embedder_type
    else:
        from literature_rag.adapters.providers.openai import OpenAIEmbedder as embedder_type
    embedder = embedder_type(settings.embedding_model, settings.embedding_dimensions,
                             settings.embedding_api_key.get_secret_value(), settings.embedding_base_url)
    vectors = ChromaVectorStore(root / 'chroma', settings.embedding_provider,
                                settings.embedding_model, settings.embedding_dimensions)
    return embedder, vectors


class _ReadOnlyMetadata:
    def __init__(self, path, sqlite3):
        from literature_rag.adapters.sqlite.metadata_store import SqliteMetadataStore

        class Store(SqliteMetadataStore):
            def _connect(self):
                conn = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)
                conn.row_factory = sqlite3.Row
                return conn

        self.store = Store(path)

    def __getattr__(self, name):
        return getattr(self.store, name)


class LiteratureRuntime:
    """Cache immutable library resources while keeping each tool's service state local."""

    def __init__(self, data_dir):
        import sqlite3
        from literature_rag.config import Settings
        self.root = Path(data_dir).resolve()
        self.settings = Settings(_env_file=Path(__file__).resolve().parent / '.env.literature')
        self.metadata = _ReadOnlyMetadata(self.root / 'metadata.sqlite3', sqlite3).store
        self.embedder = None
        self.vectors = None
        self.table_relations = None
        self.visual_catalog = None
        self.visual_assets = None
        self.visual_assets_validated = False
        self.body_catalog = None
        self.reranker = None
        self.trace_store = None

    def search_clients(self):
        if self.embedder is None or self.vectors is None:
            self.embedder, self.vectors = _search_clients(self.settings, self.root)
        return self.embedder, self.vectors

    def tables(self):
        if self.table_relations is None:
            from literature_rag.application.table_evidence import TableRelations
            self.table_relations = TableRelations.load(
                self.root, self.metadata, self.settings.embedding_provider,
                self.settings.embedding_model, self.settings.embedding_dimensions)
        return self.table_relations

    def images(self, *, full=False, validate=False):
        if full:
            if self.visual_catalog is None:
                from literature_rag.application.visual_evidence import VisualCatalog
                self.visual_catalog = VisualCatalog.load(
                    self.root, self.metadata, self.settings.embedding_provider,
                    self.settings.embedding_model, self.settings.embedding_dimensions)
            return self.visual_catalog
        if self.visual_assets is None or (validate and not self.visual_assets_validated):
            from literature_rag.application.visual_evidence import VisualAssetDirectory
            self.visual_assets = VisualAssetDirectory.load(
                self.root, self.metadata if validate else None)
            self.visual_assets_validated = validate or self.visual_assets_validated
        return self.visual_assets

    def body(self):
        if self.body_catalog is None:
            from literature_rag.application.body_context import BodySectionCatalog
            self.body_catalog = BodySectionCatalog.load(self.root, self.metadata)
        return self.body_catalog

    def reranker_client(self):
        if self.reranker is None:
            from literature_rag.adapters.providers.rerank import build_reranker
            self.reranker = build_reranker(self.settings)
        return self.reranker

    def tools_store(self):
        if self.trace_store is None:
            from literature_rag.application.tools import ToolTraceStore
            self.trace_store = ToolTraceStore(
                Path(__file__).resolve().parents[1] / '.rag-data/tool-traces.sqlite3')
        return self.trace_store

    def close(self):
        for client in (self.embedder, self.reranker):
            close = getattr(getattr(client, 'client', None), 'close', None)
            if close:
                try:
                    close()
                except Exception:
                    pass


def _answer_clients(settings, root, body, worker_started):
    if settings.llm_provider == 'deepseek':
        from literature_rag.adapters.providers.deepseek import DeepSeekGenerator as generator_type
    else:
        from literature_rag.adapters.providers.openai import OpenAIGenerator as generator_type
    generation_options = ({'thinking_enabled': settings.llm_thinking_enabled,
                           'reasoning_effort': settings.llm_reasoning_effort}
                          if settings.llm_provider == 'deepseek' else {
                              'reasoning_effort': settings.llm_reasoning_effort,
                              'timeout_seconds': settings.llm_timeout_seconds,
                              'proxy_url': settings.llm_proxy_url,
                              'actor_authorization': settings.llm_actor_authorization.get_secret_value()
                                  if settings.llm_actor_authorization else None})
    if settings.visual_retrieval_enabled:generation_options['visual_root']=root
    generator = generator_type(settings.llm_model, settings.llm_api_key.get_secret_value(), settings.llm_base_url,
                               answer_guidance_enabled=settings.answer_guidance_enabled,**generation_options)
    evidence_reviewer=None
    if getattr(settings,'evidence_review_enabled',False):
        from literature_rag.application.evidence_review import EvidenceReviewService
        from literature_rag.adapters.providers.evidence_review import DeepSeekEvidenceReviewer
        review_provider=DeepSeekEvidenceReviewer(settings.llm_model,settings.llm_api_key.get_secret_value(),
            settings.llm_base_url,thinking_enabled=settings.llm_thinking_enabled,
            reasoning_effort=settings.llm_reasoning_effort,timeout_seconds=settings.evidence_review_timeout_seconds,
            max_output_tokens=settings.evidence_review_max_output_tokens,
            visual_root=root if settings.visual_retrieval_enabled else None,
            diagnostic=settings.corrective_review_enabled,
            diagnosis_version=settings.corrective_review_version,
            diagnosis_policy=settings.diagnosis_policy(),
            diagnostics_dir=Path(__file__).resolve().parents[1]/'.rag-data'/'review-diagnostics')
        budget=request_budget(body)
        evidence_reviewer=EvidenceReviewService(review_provider,visual_root=root if settings.visual_retrieval_enabled else None,
            deadline=worker_started+budget-5)
    return generator, evidence_reviewer


def main(body, runtime=None):
    owned = runtime is None
    tool = body.get('tool_call', {}).get('tool') if isinstance(body.get('tool_call'), dict) else None
    if runtime is None and tool not in ('describe_experiment_data', 'query_experiment_data'):
        runtime = LiteratureRuntime(body['data_dir'])
    try:
        result = _execute(body, runtime)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False))
    finally:
        if owned and runtime is not None:
            runtime.close()


class DirectoryVectorSearch:
    """One query embedding. Legacy snapshots use body vectors until the next publication."""
    def __init__(self, runtime, timeout):
        from literature_rag.config import PAPER_DISCOVERY_RELAXED_SCORE
        self.runtime = runtime
        self.timeout = min(timeout, 10)
        self.source = 'papers' if (runtime.root / 'paper-vectors.json').is_file() else 'chunks'
        self.threshold = runtime.settings.paper_discovery_min_score
        self.relaxed_threshold = getattr(runtime.settings, 'paper_discovery_relaxed_score', PAPER_DISCOVERY_RELAXED_SCORE)
        self.usage = None

    def __call__(self, query):
        if not (self.runtime.root / 'chroma/chroma.sqlite3').is_file():
            raise FileNotFoundError('missing vector index')
        embedder, vectors = self.runtime.search_clients()
        vector = embedder.embed_query(query, timeout_seconds=self.timeout)
        self.usage = getattr(embedder, 'last_usage', None)
        if self.source == 'papers':
            from literature_rag.adapters.chroma.paper_index import search_papers
            # Thresholds apply after identity filtering and lexical lookup. Keep
            # the same raw shortlist for both passes and offline comparisons.
            return search_papers(self.runtime.root, vectors, vector, 0.0)
        matches = {m.chunk_id: m.score for m in vectors.search(vector, 50)}
        scores = {}
        if matches:
            for chunk in self.runtime.metadata.get_chunks(list(matches)):
                scores[chunk.document_id] = max(scores.get(chunk.document_id, 0), matches[chunk.id])
        return scores


def _execute(body, runtime):
    from time import perf_counter
    worker_started=perf_counter()
    tool = body.get('tool_call', {}).get('tool')
    # The server controls semantic discovery. Tool arguments cannot override the setting.
    if tool == 'list_papers':
        from literature_rag.application.tools import LiteratureTools
        semantic = None
        if runtime.settings.paper_discovery_semantic:
            semantic = DirectoryVectorSearch(runtime, request_budget(body))
        from literature_rag.application.directory_page_cache import DirectoryPageCache
        store = runtime.tools_store()
        cache = DirectoryPageCache(store.path, body['run_id'], runtime.root, runtime.settings, body['tool_call'])
        return LiteratureTools(None, runtime.root, store, directory_search=semantic, directory_cache=cache).call(
            body['tool_call'], run_id=body['run_id'], parent_call_id=body.get('parent_call_id'))
    # SQL workers never need vector stores, embedding clients or generation providers.
    if tool in ('describe_experiment_data', 'query_experiment_data'):
        from app.experiment_sql import execute
        from literature_rag.application.tools import ToolTraceStore
        store = ToolTraceStore(Path(__file__).resolve().parents[1]/'.rag-data/tool-traces.sqlite3')
        return execute(body['tool_call'], body['run_id'], store)

    from dataclasses import asdict
    from literature_rag.config import Settings
    from literature_rag.application.retrieve import RetrievalService
    from literature_rag.application.context import ContextOptions
    from literature_rag.diagnostics import configuration_snapshot, combined_usage
    from literature_rag.domain.errors import ProviderError, InfrastructureError

    root = runtime.root
    assembling = 'assemble_scoped_search' in body
    answering = 'tool_call' not in body and not assembling
    needs_search = answering or (not assembling and tool == 'search_literature')
    if needs_search and not (root / 'chroma/chroma.sqlite3').is_file():
        raise FileNotFoundError('missing vector index')
    settings = runtime.settings
    if not answering:
        # The Agent already constructs its search query. Do not rewrite it again.
        settings = settings.model_copy(update={'query_rewrite_enabled': False, 'query_rewrite_mode': 'dual'})
    if needs_search and (settings.embedding_provider not in ('openai', 'dashscope') or
                         not all((settings.embedding_api_key, settings.embedding_model, settings.embedding_dimensions))):
        raise ValueError('missing or unsupported embedding configuration')
    if answering and (settings.llm_provider not in ('openai', 'deepseek') or
                      not all((settings.llm_api_key, settings.llm_model))):
        raise ValueError('missing or unsupported generation configuration')

    metadata = runtime.metadata
    embedder = vectors = None
    if needs_search:
        embedder, vectors = runtime.search_clients()
    need_tables, need_visual = sidecar_needs(body)
    table_relations = None
    if settings.table_retrieval_enabled and need_tables:
        from literature_rag.application.table_evidence import TableVectorSearch
        table_relations = runtime.tables()
        if needs_search:
            vectors = TableVectorSearch(vectors, table_relations)
    visual_catalog=None
    if settings.visual_retrieval_enabled and need_visual == 'full':
        from literature_rag.application.visual_evidence import VisualVectorSearch
        visual_catalog=runtime.images(full=True)
        if needs_search:
            vectors = VisualVectorSearch(vectors, visual_catalog)
    elif settings.visual_retrieval_enabled and need_visual == 'assets':
        visual_catalog = runtime.images(validate=tool in IMAGE_TOOLS)
    query_rewriter=None
    if answering and settings.query_rewrite_enabled:
        from literature_rag.adapters.providers.query_rewrite import DeepSeekQueryRewriter
        query_rewriter=DeepSeekQueryRewriter(settings.query_rewrite_model or settings.llm_model,
            (settings.query_rewrite_api_key or settings.llm_api_key).get_secret_value(),
            settings.query_rewrite_base_url or settings.llm_base_url,settings.query_rewrite_timeout_seconds)
    reranker=None
    rerank_calls=[]
    if needs_search and settings.rerank_enabled:
        provider_reranker = runtime.reranker_client()

        class CapturedReranker:
            @property
            def last_call(self):return provider_reranker.last_call

            def rerank(self,*args,**kwargs):
                try:return provider_reranker.rerank(*args,**kwargs)
                finally:
                    if provider_reranker.last_call is not None:rerank_calls.append(provider_reranker.last_call)
        reranker=CapturedReranker()
    evidence_by_chunk = {}
    generation_calls = []
    generated_answers = []
    evidence_reviewer = None
    if answering:
        from literature_rag.application.answer_question import AnswerService
        from literature_rag.application.citations import RecordingCitationValidator
        generator, evidence_reviewer = _answer_clients(settings, root, body, worker_started)
        citation_validator = RecordingCitationValidator(attempt_number=lambda: len(generation_calls))

        class CapturedGenerator:
            model_name = generator.model_name

            def generate(self, *args):
                call = {'attempt': len(generation_calls) + 1, 'usage': None, 'outcome': 'failed'}
                generation_calls.append(call)
                try:
                    result = generator.generate(*args)
                    generated_answers.append(result)
                    call['outcome'] = 'generated'
                    return result
                finally:
                    call['usage'] = getattr(generator, 'last_usage', None)
                    call['model_info'] = getattr(generator, 'last_model_info', None)

    configuration = configuration_snapshot(Path(__file__).resolve().parent / '.env.literature', settings=settings)
    if 'tool_call' in body:
        configuration['query_rewrite'] = dict(enabled=False, reason='agent_supplies_query')
        configuration['tool_query_policy'] = 'agent_query_paper_scoped_search_and_rerank_v2'
    configuration['documents'] = [
        {'document_id': doc.id, 'filename': doc.filename, 'file_hash': doc.file_hash}
        for doc in metadata.list_documents() if doc.status.value == 'completed'
    ]
    if (root/'structure.json').is_file():
        from hashlib import sha256
        configuration['library_structure_sha256']=sha256((root/'structure.json').read_bytes()).hexdigest()
    seed_evidence=[]
    context_diagnostics={}
    query_embedding_calls=[]

    class CapturedRetriever(RetrievalService):
        def retrieve(self, *args, **kwargs):
            try:evidences = super().retrieve(*args, **kwargs)
            finally:
                seed_evidence.extend(asdict(e) for e in self.last_seed_evidences)
                context_diagnostics.update(self.last_context_diagnostics)
                if settings.rerank_enabled:context_diagnostics['rerank']=self.last_rerank_diagnostics
                if settings.query_rewrite_enabled:
                    context_diagnostics['query_rewrite']=self.last_query_diagnostics
                    query_embedding_calls.extend(self.last_query_embedding_calls)
                elif settings.corrective_review_enabled:
                    query_embedding_calls.extend(getattr(self,'last_query_embedding_calls',[]))
            evidence_by_chunk.update({e.chunk_id: e for e in evidences})
            return evidences

    try:
        context_options=ContextOptions(settings.context_expansion_enabled,settings.context_neighbor_radius,
                                      settings.context_max_evidence_chars,settings.context_max_total_chars)
        body_context_catalog=None
        if settings.context_expansion_strategy == 'body_section' and (assembling or tool not in IMAGE_TOOLS):
            body_context_catalog=runtime.body()
        service_type = CapturedRetriever if answering else RetrievalService
        retriever = service_type(metadata, vectors, embedder,context_options,table_relations,reranker,
            body_context_catalog=body_context_catalog,query_rewriter=query_rewriter,
            query_rewrite_mode=settings.query_rewrite_mode if settings.query_rewrite_enabled else 'dual',
            visual_catalog=visual_catalog,visual_max_images=settings.visual_max_images,
            visual_max_total_bytes=settings.visual_max_total_bytes)
        if assembling:
            from literature_rag.application.tools import LiteratureTools, SHARED_SEARCH_HITS_PER_DOCUMENT
            from literature_rag.domain.models import Evidence
            from literature_rag.stage_trace import records
            payload = body['assemble_scoped_search']
            seeds = [Evidence(**row) for row in payload['seeds']]
            if not 1 <= len(seeds) <= SHARED_SEARCH_HITS_PER_DOCUMENT or len({s.document_id for s in seeds}) != 1:
                raise ValueError('Invalid shared search evidence')
            expanded = retriever.assemble_context(seeds, payload['query'])
            output = LiteratureTools(retriever, root, None).search_result(expanded)
            return dict(result=output, context_diagnostics=retriever.last_context_diagnostics,
                        internal_steps=records())
        if 'tool_call' in body:
            from literature_rag.application.tools import LiteratureTools
            store = runtime.tools_store()
            toolset = LiteratureTools(retriever, root, store, min_score=settings.min_score,
                provenance=configuration)
            return toolset.call(body['tool_call'], run_id=body['run_id'],
                parent_call_id=body.get('parent_call_id'),
                defer_search_registration=body.get('defer_search_registration', False),
                rank_search_only=body.get('rank_search_only', False))
        if settings.corrective_review_enabled:
            from literature_rag.application.corrective_review import CorrectiveReviewService,TargetedEvidenceReader
            evidence_reviewer=CorrectiveReviewService(evidence_reviewer,TargetedEvidenceReader(retriever),
                deadline=evidence_reviewer.deadline)
        service = AnswerService(retriever, CapturedGenerator(), citation_validator,
            reviewer=evidence_reviewer)
        answer = service.answer(body['question'], settings.top_k, settings.min_score)
        evidence_by_chunk = {e.chunk_id:e for e in service.last_evidences}
        if settings.corrective_review_enabled:
            query_embedding_calls.extend(evidence_reviewer.last_trace.get('supplement',{}).get('query_embedding_calls',[]))
    except (ProviderError, InfrastructureError) as error:
        if not answering:
            raise  # Tool failures use the structured worker protocol.
        print(json.dumps({'status': 'failed', 'answer': '', 'citations': [],
                          'reason_code': 'provider_error' if isinstance(error, ProviderError) else 'retrieval_error',
                          'error_status': 503, 'configuration': configuration,
                          'retrieved_evidence': [asdict(e) for e in evidence_by_chunk.values()],
                          'retrieval_seed_evidence': seed_evidence, 'context_assembly': context_diagnostics,
                          'embedding_usage': combined_usage(query_embedding_calls) if (settings.query_rewrite_enabled or settings.corrective_review_enabled) else getattr(embedder, 'last_usage', None),
                          **({'query_embedding_calls':query_embedding_calls} if settings.corrective_review_enabled else {}),
                          **({'query_embedding_calls':query_embedding_calls,'query_rewrite_calls':
                              [query_rewriter.last_call] if query_rewriter.last_call else []} if settings.query_rewrite_enabled else {}),
                          **({'rerank_calls':rerank_calls} if settings.rerank_enabled else {}),
                          'generation_calls': generation_calls, 'citation_validation': citation_validator.snapshot(),
                          **({'evidence_review':evidence_reviewer.last_trace} if evidence_reviewer is not None else {}),
                          'claims': [], 'latency_ms': 0}, ensure_ascii=False))
        return
    citations = []
    for citation in answer.citations:
        evidence = evidence_by_chunk[citation.chunk_id]
        citations.append({**asdict(citation), 'document_id': evidence.document_id, 'excerpt': evidence.text})
    print(json.dumps({'status': answer.status.value, 'answer': answer.answer, 'citations': citations,
                      'latency_ms': answer.latency_ms, 'reason_code': answer.reason_code,
                      'configuration': configuration, 'generation_calls': generation_calls,
                      'citation_validation': citation_validator.snapshot(),
                      **({'evidence_review':evidence_reviewer.last_trace} if evidence_reviewer is not None else {}),
                      **({'review_summary':evidence_reviewer.last_summary} if settings.corrective_review_enabled else {}),
                      'embedding_usage': combined_usage(query_embedding_calls) if (settings.query_rewrite_enabled or settings.corrective_review_enabled) else getattr(embedder, 'last_usage', None),
                      **({'query_embedding_calls':query_embedding_calls} if settings.corrective_review_enabled else {}),
                      **({'query_embedding_calls':query_embedding_calls,'query_rewrite_calls':
                          [query_rewriter.last_call] if query_rewriter.last_call else []} if settings.query_rewrite_enabled else {}),
                      **({'rerank_calls':rerank_calls} if settings.rerank_enabled else {}),
                      'claims': [asdict(claim) for claim in service.last_generated_answer.claims] if answer.status.value == 'answered' else [],
                      'retrieval_seed_evidence': seed_evidence, 'context_assembly': context_diagnostics,
                      'retrieved_evidence': [asdict(e) for e in evidence_by_chunk.values()]}, ensure_ascii=False))


def run_stream():
    """Private request/reply channel. Keep only the interpreter alive across calls."""
    from literature_rag.diagnostics import sanitize_worker_exception_details, worker_exception_details
    from literature_rag.stage_trace import StageTrace

    runtime = None
    for line in sys.stdin.buffer:
        request_id = None
        candidate = runtime
        owns_candidate = False
        try:
            request = json.loads(line)
            request_id = request['request_id']
            body = request['body']
            if 'tool_call' not in body and 'assemble_scoped_search' not in body:
                raise ValueError('expected a tool or shared context request')
            data_dir = Path(body['data_dir']).resolve()
            candidate = runtime
            owns_candidate = False
            if candidate is None:
                candidate = LiteratureRuntime(data_dir)
                owns_candidate = True
            elif candidate.root != data_dir:
                raise ValueError('worker data directory cannot change during a session')
            with StageTrace():
                result = _execute(body, candidate)
            # Commit a newly created runtime only after the request completed.
            # An invalid first request must not poison the worker with a bad
            # data directory or partially initialized library resources.
            if owns_candidate:
                runtime = candidate
            reply = dict(request_id=request_id, result=result)
        except Exception as error:
            if owns_candidate and candidate is not runtime:
                candidate.close()
            reply = dict(request_id=request_id,
                         error=sanitize_worker_exception_details(worker_exception_details(error)))
        sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=False).encode('utf-8') + b'\n')
        sys.stdout.buffer.flush()
    if runtime is not None:
        runtime.close()


def run_cli():
    body = None
    try:
        body = json.loads(sys.stdin.read())
        from literature_rag.stage_trace import StageTrace
        with StageTrace():
            main(body)
    except Exception as error:
        if isinstance(body, dict) and ('tool_call' in body or 'assemble_scoped_search' in body):
            from literature_rag.diagnostics import TOOL_WORKER_ERROR_PREFIX, worker_exception_details
            print(TOOL_WORKER_ERROR_PREFIX + json.dumps(worker_exception_details(error)), file=sys.stderr)
        else:
            print(type(error).__name__, file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    run_stream() if '--server' in sys.argv[1:] else run_cli()
