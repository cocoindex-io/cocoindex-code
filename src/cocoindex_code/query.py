"""Query implementation for codebase search."""

from __future__ import annotations

import heapq
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np

from .schema import QueryResult
from .shared import EMBEDDER, QUERY_EMBED_PARAMS, SQLITE_DB

# sqlite-vec rejects a KNN query whose k is larger than this.
_MAX_KNN_K = 4096
# A path-filtered search reads a KNN prefix of 4x the rows it needs, and at
# least this many. When that prefix holds too few path matches, a full scan
# costs about as much as a larger prefix would, so it answers instead.
_PATH_KNN_MIN_K = 1000


def _l2_to_score(distance: float) -> float:
    """Convert L2 distance to cosine similarity (exact for unit vectors)."""
    return 1.0 - distance * distance / 2.0


def _checked(rows: list[tuple[Any, ...]], query_shape: str) -> list[tuple[Any, ...]]:
    """Return *rows*, failing loudly if any of them carries a NULL distance.

    The hidden vec0 distance column is populated only by the KNN plan.
    A distance is also NULL when either vector has a NaN component: SQLite
    stores a NaN result as NULL (#270).
    A missing distance cannot be ranked or converted to a similarity score.
    """
    bad = next((row for row in rows if row[5] is None), None)
    if bad is not None:
        raise RuntimeError(
            f"Vector index returned a row with no distance ({query_shape}, "
            f"file_path={bad[0]!r}). Please report this at "
            "https://github.com/cocoindex-io/cocoindex-code/issues along with "
            "the output of `ccc doctor`."
        )
    return rows


def _knn_query(
    conn: sqlite3.Connection,
    embedding_bytes: bytes,
    k: int,
    language: str | None = None,
) -> list[tuple[Any, ...]]:
    """Run a vec0 KNN query, optionally constrained to a language partition."""
    if language is not None:
        return _checked(
            conn.execute(
                """
                SELECT file_path, language, content, start_line, end_line, distance
                FROM code_chunks_vec
                WHERE embedding MATCH ? AND k = ? AND language = ?
                ORDER BY distance
                """,
                (embedding_bytes, k, language),
            ).fetchall(),
            f"knn language={language!r}",
        )
    return _checked(
        conn.execute(
            """
            SELECT file_path, language, content, start_line, end_line, distance
            FROM code_chunks_vec
            WHERE embedding MATCH ? AND k = ?
            ORDER BY distance
            """,
            (embedding_bytes, k),
        ).fetchall(),
        "knn unfiltered",
    )


def _path_knn_query(
    conn: sqlite3.Connection,
    embedding_bytes: bytes,
    limit: int,
    offset: int,
    languages: list[str] | None,
    paths: list[str],
) -> list[tuple[Any, ...]] | None:
    """Return a page of the nearest rows matching *paths*, read from a KNN prefix.

    vec0 cannot filter a KNN query on an auxiliary column such as `file_path`,
    so the query computes each row's path match next to it.

    Returns None when the full scan must answer instead: for more than one
    distinct language, a limit below 1 or a negative offset (whose SQL meaning
    the full scan keeps), or a page that ends past `_MAX_KNN_K`; when the
    prefix holds fewer than `offset + limit` matches and is not the whole
    partition; and when a row has no distance. A missing distance means a
    stored vector has a NaN component, and such a vector can also hide real
    neighbors from the KNN plan, so the prefix can't be trusted.
    """
    distinct_languages = set(languages or ())
    wanted = offset + limit
    if len(distinct_languages) > 1 or limit <= 0 or offset < 0 or wanted > _MAX_KNN_K:
        return None
    language = distinct_languages.pop() if distinct_languages else None

    path_match = " OR ".join("file_path GLOB ?" for _ in paths)
    language_clause = "AND language = ?" if language is not None else ""
    sql = f"""
        SELECT file_path, language, content, start_line, end_line, distance,
               ({path_match}) AS path_matches
        FROM code_chunks_vec
        WHERE embedding MATCH ? AND k = ? {language_clause}
        ORDER BY distance
    """
    k = min(_MAX_KNN_K, max(4 * wanted, _PATH_KNN_MIN_K))
    params: list[Any] = [*paths, embedding_bytes, k]
    if language is not None:
        params.append(language)
    prefix = conn.execute(sql, params).fetchall()
    if any(row[5] is None for row in prefix):
        return None
    matches = [row[:6] for row in prefix if row[6]]
    # A prefix shorter than k is the whole partition.
    if len(matches) >= wanted or len(prefix) < k:
        return matches[offset:wanted]
    return None


def _full_scan_query(
    conn: sqlite3.Connection,
    embedding_bytes: bytes,
    limit: int,
    offset: int,
    languages: list[str] | None = None,
    paths: list[str] | None = None,
) -> list[tuple[Any, ...]]:
    """Full scan with SQL-level distance computation and filtering."""
    conditions: list[str] = []
    filter_params: list[str] = []

    if languages:
        placeholders = ",".join("?" for _ in languages)
        conditions.append(f"language IN ({placeholders})")
        filter_params.extend(languages)

    if paths:
        path_clauses = " OR ".join("file_path GLOB ?" for _ in paths)
        conditions.append(f"({path_clauses})")
        filter_params.extend(paths)

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    # SQLite stores a NaN result as NULL, so a stored vector with a NaN
    # component gets a NULL distance, and a plain ORDER BY puts NULLs first.
    # Sort them last and drop them here, so they never take the place of a real
    # match (#270). Filtering them out in SQL instead (`WHERE l2 IS NOT NULL`
    # around a subquery) makes SQLite compute every distance twice.
    rows = conn.execute(
        f"""
        SELECT file_path, language, content, start_line, end_line,
               vec_distance_L2(embedding, ?) AS l2
        FROM code_chunks_vec
        {where}
        ORDER BY l2 NULLS LAST
        LIMIT ? OFFSET ?
        """,
        (embedding_bytes, *filter_params, limit, offset),
    ).fetchall()
    return [row for row in rows if row[5] is not None]


async def query_codebase(
    query: str,
    target_sqlite_db_path: Path,
    env: Any,
    limit: int = 10,
    offset: int = 0,
    languages: list[str] | None = None,
    paths: list[str] | None = None,
) -> list[QueryResult]:
    """
    Perform vector similarity search using vec0 KNN index.

    Uses sqlite-vec's vec0 virtual table for indexed nearest-neighbor search.
    Language filtering uses vec0 partition keys for exact index-level filtering.
    Path filtering keeps the path matches of a KNN prefix, and falls back to a
    full scan with distance computation when no prefix can answer.
    """
    if not target_sqlite_db_path.exists():
        raise RuntimeError(
            f"Index database not found at {target_sqlite_db_path}. "
            "Please run a query with refresh_index=True first."
        )

    db = env.get_context(SQLITE_DB)
    embedder = env.get_context(EMBEDDER)
    query_params = env.get_context(QUERY_EMBED_PARAMS)

    # Generate query embedding.
    query_embedding = await embedder.embed(query, **query_params)
    if not np.isfinite(query_embedding).all():
        raise RuntimeError(
            "The embedding model returned a query vector with NaN or infinite "
            "values, so search results cannot be ranked."
        )

    embedding_bytes = query_embedding.astype("float32").tobytes()

    with db.readonly() as conn:
        if paths:
            path_rows = _path_knn_query(conn, embedding_bytes, limit, offset, languages, paths)
            if path_rows is None:
                path_rows = _full_scan_query(conn, embedding_bytes, limit, offset, languages, paths)
            rows = path_rows
        elif not languages or len(languages) == 1:
            lang = languages[0] if languages else None
            rows = _knn_query(conn, embedding_bytes, limit + offset, lang)
        else:
            fetch_k = limit + offset
            rows = heapq.nsmallest(
                fetch_k,
                (
                    row
                    for lang in languages
                    for row in _knn_query(conn, embedding_bytes, fetch_k, lang)
                ),
                key=lambda r: r[5],
            )

    if not paths:
        rows = rows[offset:]

    return [
        QueryResult(
            file_path=file_path,
            language=language,
            content=content,
            start_line=start_line,
            end_line=end_line,
            score=_l2_to_score(distance),
        )
        for file_path, language, content, start_line, end_line, distance in rows
    ]
