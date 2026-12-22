"""Tests for the SQL layer of codebase search (issue #270).

These run against a real in-memory ``vec0`` table built with the same DDL the
indexer produces, so they exercise actual sqlite-vec behaviour rather than a
mock: which query shapes yield a usable ``distance``, and which yield NULL.
No embedding model is involved — vectors are supplied directly.
"""

from __future__ import annotations

import contextlib
import math
import re
import sqlite3
import struct
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cocoindex_code.query import (
    _MAX_KNN_K,
    _checked,
    _full_scan_query,
    _knn_query,
    query_codebase,
)
from cocoindex_code.shared import EMBEDDER, QUERY_EMBED_PARAMS, SQLITE_DB

DIM = 4

# Mirrors the vec0 table the indexer mounts: an INTEGER primary key, `language`
# as the partition key, the payload columns as auxiliary (`+`) columns, and the
# vector last.  See `indexer_main` in cocoindex_code/indexer.py.
_DDL = f"""
CREATE VIRTUAL TABLE "code_chunks_vec" USING vec0(
    id INTEGER primary key,
    +file_path TEXT,
    language TEXT partition key,
    +content TEXT,
    +start_line INTEGER,
    +end_line INTEGER,
    embedding float[{DIM}]
)
"""

_ROWS = [
    (0, "src/main.py", "python", "fibonacci", 1, 5, (1.0, 0.0, 0.0, 0.0)),
    (1, "src/util.py", "python", "parse csv", 1, 5, (0.0, 1.0, 0.0, 0.0)),
    (2, "lib/db.py", "python", "connect", 1, 5, (0.0, 0.0, 1.0, 0.0)),
    (3, "lib/api.rs", "rust", "handler", 1, 5, (0.0, 0.0, 0.0, 1.0)),
]


_INSERT = (
    "INSERT INTO code_chunks_vec"
    "(id, file_path, language, content, start_line, end_line, embedding)"
    " VALUES (?,?,?,?,?,?,?)"
)

_QUERY = struct.pack(f"{DIM}f", 1.0, 0.0, 0.0, 0.0)


def _vec(values: tuple[float, ...]) -> bytes:
    return struct.pack(f"{len(values)}f", *values)


def _connect() -> sqlite3.Connection:
    sqlite_vec = pytest.importorskip("sqlite_vec")
    c = sqlite3.connect(":memory:")
    c.enable_load_extension(True)
    sqlite_vec.load(c)
    c.enable_load_extension(False)
    c.execute(_DDL)
    return c


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = _connect()
    c.executemany(_INSERT, [(*row[:6], _vec(row[6])) for row in _ROWS])
    return c


def _at_rank(rank: int) -> bytes:
    """A unit vector whose distance from `_QUERY` grows with *rank*."""
    angle = rank * math.pi / 8192
    return _vec((math.cos(angle), math.sin(angle), 0.0, 0.0))


def _language(rank: int) -> str:
    return "rust" if rank % 100 == 0 else "python"


_DEEP_ROWS = _MAX_KNN_K + 104


def _deep_conn() -> sqlite3.Connection:
    """More rows than one KNN query can return, ranked by distance from `_QUERY`.

    Row `rank` holds the content `chunk {rank}` and the language `_language(rank)`.
    """
    c = _connect()
    c.executemany(
        _INSERT,
        [
            (rank, f"src/f{rank}", _language(rank), f"chunk {rank}", 1, 5, _at_rank(rank))
            for rank in range(_DEEP_ROWS)
        ],
    )
    return c


def _trace(c: sqlite3.Connection) -> list[str]:
    """Record every statement *c* runs, with its parameters filled in."""
    statements: list[str] = []
    c.set_trace_callback(statements.append)
    return statements


def _knn_ks(statements: list[str]) -> list[int]:
    """The `k` of each KNN statement in a trace."""
    return [int(m.group(1)) for s in statements if (m := re.search(r"\bk = (\d+)", s))]


def test_full_scan_query_with_path_filter_returns_usable_distances(
    conn: sqlite3.Connection,
) -> None:
    """`--path` filtering must produce real distances, not NULLs (issue #270)."""
    rows = _full_scan_query(conn, _vec((1.0, 0.0, 0.0, 0.0)), limit=10, offset=0, paths=["src/*"])

    assert [row[0] for row in rows] == ["src/main.py", "src/util.py"]
    assert all(isinstance(row[5], float) for row in rows)
    # Nearest first: main.py is the exact match.
    assert rows[0][5] == pytest.approx(0.0)


def test_full_scan_query_combines_language_and_path_filters(conn: sqlite3.Connection) -> None:
    rows = _full_scan_query(
        conn,
        _vec((0.0, 0.0, 1.0, 0.0)),
        limit=10,
        offset=0,
        languages=["python"],
        paths=["lib/*"],
    )

    assert [row[0] for row in rows] == ["lib/db.py"]
    assert rows[0][5] == pytest.approx(0.0)


def test_full_scan_skips_vectors_with_nan(conn: sqlite3.Connection) -> None:
    """SQLite returns a NaN distance as NULL, and NULL sorts first (#270)."""
    conn.execute(
        "INSERT INTO code_chunks_vec"
        "(id, file_path, language, content, start_line, end_line, embedding)"
        " VALUES (?,?,?,?,?,?,?)",
        (4, "src/nan.py", "python", "broken", 1, 5, _vec((float("nan"), 0.0, 0.0, 0.0))),
    )
    query = _vec((1.0, 0.0, 0.0, 0.0))

    rows = _full_scan_query(conn, query, limit=10, offset=0, paths=["src/*"])
    assert [row[0] for row in rows] == ["src/main.py", "src/util.py"]
    # A page past the last real match holds only the NaN row, which is dropped.
    assert _full_scan_query(conn, query, limit=1, offset=2, paths=["src/*"]) == []

    page = _full_scan_query(
        conn,
        query,
        limit=1,
        offset=1,
        languages=["python", "rust"],
        paths=["src/*", "no-match/*"],
    )
    assert [row[:5] for row in page] == [("src/util.py", "python", "parse csv", 1, 5)]
    assert page[0][5] == pytest.approx(2**0.5)


def test_knn_query_returns_usable_distances(conn: sqlite3.Connection) -> None:
    unfiltered = _knn_query(conn, _vec((1.0, 0.0, 0.0, 0.0)), k=4)
    assert len(unfiltered) == 4
    assert all(isinstance(row[5], float) for row in unfiltered)

    partitioned = _knn_query(conn, _vec((0.0, 0.0, 0.0, 1.0)), k=4, language="rust")
    assert [row[0] for row in partitioned] == ["lib/api.rs"]


def test_bare_distance_column_is_null_outside_the_knn_plan(conn: sqlite3.Connection) -> None:
    """The one shape that yields NULL distances — the failure `_checked` guards.

    `distance` is a hidden vec0 column: sqlite-vec fills it in only under the
    KNN plan and returns NULL for it on a full scan.  Locking this in documents
    *why* the guard exists, and would catch sqlite-vec changing the contract.
    """
    rows = conn.execute(
        "SELECT file_path, language, content, start_line, end_line, distance "
        "FROM code_chunks_vec WHERE file_path GLOB 'src/*'"
    ).fetchall()

    assert rows, "expected the full scan to match rows"
    assert all(row[5] is None for row in rows)

    with pytest.raises(RuntimeError) as excinfo:
        _checked(rows, "knn language='python'")

    message = str(excinfo.value)
    assert "no distance" in message
    assert "knn language='python'" in message
    assert "src/main.py" in message
    assert "issues" in message


def test_checked_passes_through_rows_with_distances() -> None:
    rows = [("src/main.py", "python", "body", 1, 5, 0.5)]
    assert _checked(rows, "knn unfiltered") is rows


# ---------------------------------------------------------------------------
# query_codebase over a real vec0 table
# ---------------------------------------------------------------------------


class _QueryEmbedder:
    """Embeds every query as `_QUERY` and counts the calls."""

    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, text: str, **kwargs: Any) -> np.ndarray:
        self.calls += 1
        return np.frombuffer(_QUERY, dtype=np.float32).copy()


class _ReadonlyDb:
    def __init__(self, c: sqlite3.Connection) -> None:
        self._conn = c

    @contextlib.contextmanager
    def readonly(self) -> Iterator[sqlite3.Connection]:
        yield self._conn


class _Env:
    """The contexts `query_codebase` reads, over a plain connection."""

    def __init__(self, c: sqlite3.Connection, embedder: _QueryEmbedder) -> None:
        self._contexts: dict[Any, Any] = {
            SQLITE_DB: _ReadonlyDb(c),
            EMBEDDER: embedder,
            QUERY_EMBED_PARAMS: {},
        }

    def get_context(self, key: Any) -> Any:
        return self._contexts[key]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "target_sqlite.db"
    path.touch()
    return path


@pytest.mark.parametrize("languages", [None, ["python"], ["rust", "python"]])
async def test_query_codebase_pages_past_the_knn_k_limit(
    db_path: Path, languages: list[str] | None
) -> None:
    """A page that ends past sqlite-vec's k limit comes from the full scan."""
    c = _deep_conn()
    statements = _trace(c)

    results = await query_codebase(
        "q", db_path, _Env(c, _QueryEmbedder()), limit=10, offset=4090, languages=languages
    )

    ranks = [rank for rank in range(_DEEP_ROWS) if not languages or _language(rank) in languages]
    assert [r.content for r in results] == [f"chunk {rank}" for rank in ranks[4090:4100]]
    assert _knn_ks(statements) == []


async def test_query_codebase_full_scan_page_matches_the_knn_page(db_path: Path) -> None:
    """Either side of the k limit, a page holds the same rows and scores."""
    c = _deep_conn()
    statements = _trace(c)
    env = _Env(c, _QueryEmbedder())

    knn_page = await query_codebase("q", db_path, env, limit=6, offset=_MAX_KNN_K - 6)
    assert _knn_ks(statements) == [_MAX_KNN_K]
    full_scan_page = await query_codebase("q", db_path, env, limit=7, offset=_MAX_KNN_K - 6)
    assert _knn_ks(statements) == [_MAX_KNN_K]

    assert [r.content for r in full_scan_page] == [
        f"chunk {rank}" for rank in range(_MAX_KNN_K - 6, _MAX_KNN_K + 1)
    ]
    assert [r.content for r in full_scan_page[:6]] == [r.content for r in knn_page]
    assert [r.score for r in full_scan_page[:6]] == pytest.approx([r.score for r in knn_page])


@pytest.mark.parametrize(
    ("languages", "knn_ks"),
    [(["python", "python"], [3]), (["rust", "python", "rust"], [3, 3])],
)
async def test_query_codebase_ignores_a_repeated_language(
    db_path: Path, languages: list[str], knn_ks: list[int]
) -> None:
    c = _deep_conn()
    statements = _trace(c)

    results = await query_codebase(
        "q", db_path, _Env(c, _QueryEmbedder()), limit=3, languages=languages
    )

    ranks = [rank for rank in range(_DEEP_ROWS) if _language(rank) in languages]
    assert [r.content for r in results] == [f"chunk {rank}" for rank in ranks[:3]]
    assert _knn_ks(statements) == knn_ks
