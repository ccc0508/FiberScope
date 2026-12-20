"""Local-only timing fixtures for scripts/evaluate_paper_discovery.py."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
from time import perf_counter
import tracemalloc

from literature_rag.application import paper_catalog
from literature_rag.application.paper_discovery import (
    clear_discovery_cache, discovery_index_health, list_papers,
)


@contextmanager
def _empty_cache():
    """Isolate FTS files, including lock files, without copying live SQLite databases."""
    key = 'FIBERSCOPE_DISCOVERY_CACHE_DIR'
    previous = os.environ.get(key)
    with tempfile.TemporaryDirectory(prefix='discovery-bench-') as cache:
        os.environ[key] = cache
        clear_discovery_cache()
        try:
            yield
        finally:
            clear_discovery_cache()
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous


def _percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower), 3)


def benchmark(library, queries, repeats, *, catalog_path=None):
    """Time an empty-cache build and warmed calls. Trace Python memory separately."""
    if repeats < 1:
        raise ValueError('repeats must be positive')
    queries = list(queries)
    with _empty_cache():
        # Browsing and identifier queries bypass FTS. Force a real build and check its coverage.
        start = perf_counter()
        health = discovery_index_health(library, catalog_path=catalog_path, rebuild=True)
        elapsed = (perf_counter() - start) * 1000
        built = not health['stale']
        size = Path(health['index_path']).stat().st_size if built else None
        samples = []
        workload = []
        for query in queries:
            result = list_papers(library, query, 0, catalog_path=catalog_path)
            workload.append(dict(query=query, matches=result['total'], method=result['retrieval_method']))
        for _ in range(repeats):
            for query in queries:
                start = perf_counter()
                list_papers(library, query, 0, catalog_path=catalog_path)
                samples.append((perf_counter() - start) * 1000)
        start = perf_counter()
        checked = discovery_index_health(library, catalog_path=catalog_path)
        health_ms = (perf_counter() - start) * 1000
        for i, row in enumerate(workload):
            timings = samples[i::len(workload)]
            row.update(p50_ms=_percentile(timings, .50), p95_ms=_percentile(timings, .95))

    # tracemalloc changes latency substantially. Exclude fixture construction and native SQLite memory.
    with _empty_cache():
        tracemalloc.start()
        try:
            discovery_index_health(library, catalog_path=catalog_path, rebuild=True)
            for query in queries:
                list_papers(library, query, 0, catalog_path=catalog_path)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    return dict(
        active_papers=health['active_papers'], indexed_papers=health['indexed_papers'],
        index_stale=checked['stale'], build_error=health.get('error_code'),
        cold_index_build_ms=round(elapsed, 3) if built else None,
        health_check_ms=round(health_ms, 3), index_bytes=size, python_peak_bytes=peak,
        samples=len(samples), repeats=repeats, workload=workload,
        query_p50_ms=_percentile(samples, .50), query_p95_ms=_percentile(samples, .95),
    )


def synthetic_benchmark(size, repeats):
    """Use the production directory loader on deterministic, hash-matched synthetic identities."""
    topics = ('refining', 'nanopaper', 'porosity', 'recycling', 'fibrillation',
              'tissue', 'coarseness', 'bonding', 'stiffness', 'hydrolysis')
    with tempfile.TemporaryDirectory(prefix='discovery-fixture-') as folder:
        root = Path(folder)
        catalog = root / 'catalog.sqlite3'
        with paper_catalog.connect(root / 'metadata.sqlite3') as db:
            db.executescript("""
                CREATE TABLE documents(id TEXT PRIMARY KEY, filename TEXT, file_hash TEXT);
                CREATE TABLE chunks(document_id TEXT PRIMARY KEY, page_start INTEGER, chunk_index INTEGER, text TEXT);
            """)
            for i in range(size):
                did = f'doc_{i:016x}'
                db.execute('INSERT INTO documents VALUES (?,?,?)', (did, f'study-{i}.pdf', f'hash{i}'))
                db.execute("INSERT INTO chunks VALUES (?,1,0,'body')", (did,))
        paper_catalog.initialize(catalog, root)
        with paper_catalog.connect(catalog) as db:
            for i in range(size):
                topic = topics[i % len(topics)]
                title = f'Paper {topic} and fiber morphology in trial {i}'
                abstract = ' '.join(
                    f'We measured {topic} in pulp series {i} under condition {j} '
                    f'and recorded tensile strength, density and moisture in sample S{i}X{j}.'
                    for j in range(8)
                )
                db.execute("""
                    INSERT INTO identities
                    (document_id,pdf_sha256,title,authors,year,label,provenance,doi,abstract)
                    VALUES (?,?,?,?,?,?,?,?,?)
                """, (f'doc_{i:016x}', f'hash{i}', title, json.dumps([f'Author{i % 20}']),
                      2015 + i % 11, '', '{}', f'10.1000/test{i}', abstract))
        queries = ['paper', 'tensile strength', 'refining', 'Author0 2015', 'S0X1',
                   'graphene', '10.1000/test0', '']
        return benchmark(root, queries, repeats, catalog_path=catalog)
