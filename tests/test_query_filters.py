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
    _PATH_KNN_MIN_K,
    _checked,
    _full_scan_query,
    _knn_query,
    _path_knn_query,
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


def _ranked_conn(file_paths: list[str]) -> sqlite3.Connection:
    """A table whose nearest row to `_QUERY` comes first in *file_paths*.

    Row `rank` holds the content `chunk {rank}`.
    """
    c = _connect()
    c.executemany(
        _INSERT,
        [
            (rank, path, "python", f"chunk {rank}", 1, 5, _at_rank(rank))
            for rank, path in enumerate(file_paths)
        ],
    )
    return c


def _mixed_conn() -> sqlite3.Connection:
    """300 rows at distinct distances: several chunks per file, two languages."""
    c = _connect()
    rows = []
    for rank in range(300):
        directory = ("src", "lib", "docs")[rank % 3]
        language, ext = ("rust", "rs") if rank % 5 == 0 else ("python", "py")
        path = f"{directory}/m{rank % 4}.{ext}"
        rows.append((rank, path, language, f"chunk {rank}", rank, rank + 3, _at_rank(rank)))
    c.executemany(_INSERT, rows)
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
# Path-filtered KNN (issue #286)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("paths", "languages", "limit", "offset"),
    [
        (["src/*"], None, 10, 0),
        (["src/*", "lib/*.rs"], None, 7, 3),
        (["lib/*"], ["python"], 10, 0),
        (["src/*"], ["rust", "rust"], 5, 2),
        (["docs/m1.*"], None, 50, 0),
        (["src/*"], None, 5, 500),
        (["nowhere/*"], None, 10, 0),
    ],
)
def test_path_knn_query_matches_the_full_scan(
    paths: list[str], languages: list[str] | None, limit: int, offset: int
) -> None:
    c = _mixed_conn()

    rows = _path_knn_query(c, _QUERY, limit, offset, languages, paths)

    assert rows is not None
    assert rows == _full_scan_query(c, _QUERY, limit, offset, languages, paths)


def test_path_knn_query_returns_a_short_page_from_an_exhausted_partition() -> None:
    c = _mixed_conn()
    statements = _trace(c)

    rows = _path_knn_query(c, _QUERY, 50, 0, ["rust"], ["src/*"])

    # 20 of the 300 rows are Rust chunks under src/, all within the first prefix.
    assert rows is not None
    assert len(rows) == 20
    assert _knn_ks(statements) == [_PATH_KNN_MIN_K]


@pytest.mark.parametrize(
    ("limit", "offset", "k"),
    [(10, 0, _PATH_KNN_MIN_K), (100, 200, 1200)],
)
def test_path_knn_query_reads_one_prefix_when_it_holds_the_page(
    limit: int, offset: int, k: int
) -> None:
    c = _ranked_conn(["src/x.py" if rank % 2 else f"lib/{rank}.py" for rank in range(5000)])
    statements = _trace(c)

    rows = _path_knn_query(c, _QUERY, limit, offset, None, ["src/*"])

    assert rows is not None
    expected = [f"chunk {rank}" for rank in range(1, 5000, 2)][offset : offset + limit]
    assert [row[2] for row in rows] == expected
    assert _knn_ks(statements) == [k]


def test_path_knn_query_gives_way_to_the_full_scan_when_the_prefix_falls_short() -> None:
    # The only matches are the 1500th to 1519th nearest rows.
    c = _ranked_conn(
        ["far/x.py" if 1500 <= rank < 1520 else f"near/{rank}.py" for rank in range(5000)]
    )
    statements = _trace(c)

    assert _path_knn_query(c, _QUERY, 10, 0, None, ["far/*"]) is None
    assert _knn_ks(statements) == [_PATH_KNN_MIN_K]


@pytest.mark.parametrize(("limit", "offset"), [(96, 4000), (1, 4095)])
def test_path_knn_query_serves_a_page_that_ends_at_the_k_limit(limit: int, offset: int) -> None:
    c = _ranked_conn([f"src/{rank}.py" for rank in range(5000)])
    statements = _trace(c)

    rows = _path_knn_query(c, _QUERY, limit, offset, None, ["src/*"])

    assert _knn_ks(statements) == [_MAX_KNN_K]
    assert rows is not None
    assert rows == _full_scan_query(c, _QUERY, limit, offset, None, ["src/*"])


@pytest.mark.parametrize(
    ("limit", "offset", "languages"),
    [
        (97, 4000, None),  # the page ends one row past the k limit
        (0, 0, None),
        (-1, 0, None),
        (10, -1, None),
        (10, 0, ["python", "rust"]),
    ],
)
def test_path_knn_query_leaves_these_requests_to_the_full_scan(
    limit: int, offset: int, languages: list[str] | None
) -> None:
    c = _mixed_conn()
    statements = _trace(c)

    assert _path_knn_query(c, _QUERY, limit, offset, languages, ["src/*"]) is None
    assert statements == []


def test_path_knn_query_gives_way_to_the_full_scan_for_a_nan_vector(
    conn: sqlite3.Connection,
) -> None:
    """A NaN vector can hide real neighbors from the KNN plan (#270)."""
    conn.execute(
        _INSERT, (4, "src/nan.py", "python", "broken", 1, 5, _vec((float("nan"), 0.0, 0.0, 0.0)))
    )

    assert _path_knn_query(conn, _QUERY, 10, 0, None, ["src/*"]) is None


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


@pytest.mark.parametrize(("first_match", "full_scan"), [(500, False), (1500, True)])
async def test_query_codebase_pages_path_matches_once(
    db_path: Path, first_match: int, full_scan: bool
) -> None:
    """Pages alike from the KNN prefix (matches from rank 500) and the full scan (1500)."""
    c = _ranked_conn(
        [
            "far/x.py" if first_match <= rank < first_match + 20 else f"near/{rank}.py"
            for rank in range(5000)
        ]
    )
    statements = _trace(c)
    embedder = _QueryEmbedder()
    env = _Env(c, embedder)

    results = await query_codebase("q", db_path, env, limit=5, offset=12, paths=["far/*"])

    assert [r.content for r in results] == [
        f"chunk {rank}" for rank in range(first_match + 12, first_match + 17)
    ]
    assert embedder.calls == 1
    assert any("vec_distance_L2" in s for s in statements) is full_scan
    assert await query_codebase("q", db_path, env, limit=5, offset=20, paths=["far/*"]) == []


async def test_query_codebase_path_search_skips_a_nan_vector(
    db_path: Path, conn: sqlite3.Connection
) -> None:
    conn.execute(
        _INSERT, (4, "src/nan.py", "python", "broken", 1, 5, _vec((float("nan"), 0.0, 0.0, 0.0)))
    )

    results = await query_codebase(
        "q", db_path, _Env(conn, _QueryEmbedder()), limit=10, paths=["src/*"]
    )

    assert [r.file_path for r in results] == ["src/main.py", "src/util.py"]


@pytest.mark.parametrize("paths", [None, []])
async def test_query_codebase_without_paths_runs_the_plain_knn_query(
    db_path: Path, conn: sqlite3.Connection, paths: list[str] | None
) -> None:
    statements = _trace(conn)

    results = await query_codebase("q", db_path, _Env(conn, _QueryEmbedder()), limit=1, paths=paths)

    assert [r.file_path for r in results] == ["src/main.py"]
    assert _knn_ks(statements) == [1]
    assert not any("GLOB" in s for s in statements)
