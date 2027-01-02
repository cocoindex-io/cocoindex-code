"""Daemon process: listener loop, project registry, request dispatch."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import importlib
import logging
import os
import signal
import socket
import sys
import threading
import time
import traceback
import weakref
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from io import BufferedWriter
from multiprocessing.connection import Client, Connection, Listener
from pathlib import Path
from types import ModuleType
from typing import Any, NamedTuple, ParamSpec, TypeVar

from ._daemon_paths import (
    DAEMON_ALREADY_RUNNING_EXIT_CODE,
    clear_last_exit_marker,
    connection_family,
    daemon_lock_path,
    daemon_log_path,
    daemon_pid_path,
    daemon_runtime_dir,
    daemon_socket_path,
    socket_identity,
    unlink_socket_if_owned,
    write_last_exit_marker,
)
from ._version import __version__
from .chunking import LoadedChunker
from .embedder_params import resolve_embedder_params
from .project import Project
from .protocol import (
    DaemonEnvRequest,
    DaemonEnvResponse,
    DaemonProjectInfo,
    DaemonStatusRequest,
    DaemonStatusResponse,
    DoctorCheckResult,
    DoctorRequest,
    DoctorResponse,
    DoctorStreamResponse,
    ErrorResponse,
    HandshakeRequest,
    HandshakeResponse,
    HeartbeatRequest,
    HeartbeatResponse,
    IndexRequest,
    IndexStreamResponse,
    IndexWaitingNotice,
    ProjectStatusRequest,
    RemoveProjectRequest,
    RemoveProjectResponse,
    Request,
    Response,
    SearchRequest,
    SearchResponse,
    SearchStreamResponse,
    StopRequest,
    StopResponse,
    decode_request,
    encode_response,
)
from .settings import (
    ChunkerMapping,
    DaemonSettings,
    UserSettings,
    format_path_for_display,
    get_host_path_mappings,
    global_settings_mtime_us,
    load_project_settings,
    load_user_settings,
    target_sqlite_db_path,
    user_settings_path,
)
from .shared import (
    Embedder,
    check_embedding,
    configure_mps_environment,
    create_embedder,
    is_sentence_transformers_installed,
)

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)


def _build_backward_compat_warning(
    user_settings: UserSettings,
    settings_path: Path,
) -> str:
    """Compose the one-time handshake warning for legacy-bridge models.

    Fired when a user's settings omit ``indexing_params`` / ``query_params`` for
    a model that was previously hardcoded to use ``prompt_name="query"`` for
    queries.  See embedder_defaults.LEGACY_QUERY_PROMPT_MODELS.
    """
    return (
        f"Your embedding model ({user_settings.embedding.model}) was previously "
        f'hardcoded to use prompt_name="query" for queries. Add the following to '
        f"{settings_path} to keep this behavior and silence this warning:\n"
        f"\n"
        f"  embedding:\n"
        f"    query_params:\n"
        f"      prompt_name: query\n"
    )


# sha256 of each chunker module's file, taken when the daemon first got the module.
# importlib returns the already loaded module on later imports (another project, or
# the same one after `ccc reset`), and that module still runs the code that was
# loaded, whatever the file holds now.
_chunker_module_sha256: weakref.WeakKeyDictionary[ModuleType, str] = weakref.WeakKeyDictionary()


def _module_sha256(mod: ModuleType) -> str:
    digest = _chunker_module_sha256.get(mod)
    if digest is None:
        # Builtin modules have no file; their code only changes with Python itself.
        file = getattr(mod, "__file__", None)
        digest = hashlib.sha256(Path(file).read_bytes()).hexdigest() if file else ""
        _chunker_module_sha256[mod] = digest
    return digest


def _resolve_chunker_registry(mappings: list[ChunkerMapping]) -> dict[str, LoadedChunker]:
    """Import the chunkers from ``ChunkerMapping`` settings entries, keyed by suffix.

    Each ``mapping.module`` must be a ``"module.path:callable"`` string importable
    from the current environment. Each chunker records that string and a hash of
    the module file it names, which is what makes a chunker edit re-process files.
    """
    registry: dict[str, LoadedChunker] = {}
    for cm in mappings:
        module_path, _, attr = cm.module.partition(":")
        if not attr:
            raise ValueError(f"chunker module {cm.module!r} must use 'module.path:callable' format")
        mod = importlib.import_module(module_path)
        module_sha256 = _module_sha256(mod)
        fn = getattr(mod, attr)
        if not callable(fn):
            raise ValueError(f"chunker {cm.module!r}: {attr!r} is not callable")
        registry[f".{cm.ext}"] = LoadedChunker(fn, spec=cm.module, module_sha256=module_sha256)
    return registry


# ---------------------------------------------------------------------------
# Project Registry
# ---------------------------------------------------------------------------


class ProjectRegistry:
    """Cache of loaded projects, keyed by project root path.

    ``_embedder`` is ``None`` when the daemon is running in "no-settings mode"
    (started before ``global_settings.yml`` existed). In that state
    ``get_project`` raises an error pointing the user at ``ccc init``; the
    daemon still serves handshakes so the client can detect the mtime
    mismatch once the file is created and trigger a supervisor respawn.
    """

    _projects: dict[str, Project]
    _embedder: Embedder | None
    _clear_mps_cache_after_index: bool
    indexing_params: dict[str, Any]
    query_params: dict[str, Any]

    def __init__(
        self,
        embedder: Embedder | None,
        indexing_params: dict[str, Any] | None = None,
        query_params: dict[str, Any] | None = None,
        clear_mps_cache_after_index: bool = False,
    ) -> None:
        self._projects = {}
        self._embedder = embedder
        self._clear_mps_cache_after_index = clear_mps_cache_after_index
        self.indexing_params = dict(indexing_params) if indexing_params else {}
        self.query_params = dict(query_params) if query_params else {}

    async def get_project(self, project_root: str) -> Project:
        """Get or create a Project for the given root. Lazy initialization."""
        if self._embedder is None:
            raise RuntimeError(
                "Daemon has no global settings loaded. Run `ccc init` to set up cocoindex-code."
            )
        if project_root not in self._projects:
            root = Path(project_root)
            project_settings = load_project_settings(root)
            project = await Project.create(
                root,
                self._embedder,
                indexing_params=self.indexing_params,
                query_params=self.query_params,
                chunker_registry=_resolve_chunker_registry(project_settings.chunkers),
                clear_mps_cache_after_index=self._clear_mps_cache_after_index,
            )
            self._projects[project_root] = project
        return self._projects[project_root]

    def remove_project(self, project_root: str) -> bool:
        """Remove a project from the registry. Returns True if it was loaded."""
        import gc

        project = self._projects.pop(project_root, None)
        if project is not None:
            project.close()
            del project
            gc.collect()
            return True
        return False

    def close_all(self) -> None:
        """Close all loaded projects and release resources."""
        import gc

        for project in self._projects.values():
            project.close()
        self._projects.clear()
        gc.collect()

    def list_projects(self) -> list[DaemonProjectInfo]:
        """List all loaded projects with their indexing state."""
        return [
            DaemonProjectInfo(
                project_root=root,
                indexing=project._index_lock.locked(),
            )
            for root, project in self._projects.items()
        ]

    def any_indexing(self) -> bool:
        """True when any loaded project currently holds its index lock."""
        return any(project._index_lock.locked() for project in self._projects.values())


# ---------------------------------------------------------------------------
# Idle reaper
# ---------------------------------------------------------------------------


class IdleReaper:
    """Tracks client activity and decides when the daemon should idle-exit.

    ``last_activity`` is refreshed on every accepted connection and again when
    each handler task finishes, so a long streaming request (e.g. an index run)
    counts as activity up to its end.
    """

    def __init__(self, timeout: timedelta, *, supervised: bool) -> None:
        self.timeout = timeout
        self.supervised = supervised
        self.last_activity = time.monotonic()

    def record_activity(self) -> None:
        self.last_activity = time.monotonic()

    def idle_seconds(self, now: float | None = None) -> float:
        return (time.monotonic() if now is None else now) - self.last_activity

    def should_exit(self, *, now: float, active_handlers: int, indexing: bool) -> bool:
        """Pure exit predicate — testable without an event loop.

        Exit only when a timeout is configured, no external supervisor owns
        the daemon lifecycle, no handler task is live, no project is indexing,
        and the idle period exceeds the timeout.
        """
        if self.timeout <= timedelta(0):
            return False
        if self.supervised:
            return False
        if active_handlers > 0 or indexing:
            return False
        return now - self.last_activity > self.timeout.total_seconds()


# ---------------------------------------------------------------------------
# Connection handler
# ---------------------------------------------------------------------------


async def handle_connection(
    conn: Connection,
    registry: ProjectRegistry,
    start_time: float,
    on_shutdown: Callable[[], None],
    settings_mtime_us: int | None,
    settings_env_names: list[str],
    handshake_warnings: list[str],
    reaper: IdleReaper,
    missing_local_embeddings: bool,
) -> None:
    """Handle a single client connection (per-request model).

    Reads exactly two messages: a ``HandshakeRequest`` followed by one
    ``Request``.  Sends the response(s) and closes the connection.
    """
    loop = asyncio.get_event_loop()
    try:
        # 1. Handshake
        data: bytes = await loop.run_in_executor(None, conn.recv_bytes)
        req = decode_request(data)

        if not isinstance(req, HandshakeRequest):
            conn.send_bytes(
                encode_response(ErrorResponse(message="First message must be a handshake"))
            )
            return

        ok = req.version == __version__
        conn.send_bytes(
            encode_response(
                HandshakeResponse(
                    ok=ok,
                    daemon_version=__version__,
                    pid=os.getpid(),
                    global_settings_mtime_us=settings_mtime_us,
                    warnings=list(handshake_warnings),
                    missing_local_embeddings=missing_local_embeddings,
                )
            )
        )
        if not ok:
            return

        # 2. Single request
        data = await loop.run_in_executor(None, conn.recv_bytes)
        req = decode_request(data)

        result = await _dispatch(req, registry, start_time, on_shutdown, settings_env_names, reaper)
        if isinstance(result, AsyncIterator):
            try:
                async for resp in result:
                    conn.send_bytes(encode_response(resp))
            except Exception as exc:
                logger.exception("Error during streaming response")
                conn.send_bytes(
                    encode_response(
                        ErrorResponse(message=str(exc), traceback=traceback.format_exc())
                    )
                )
        else:
            conn.send_bytes(encode_response(result))
    except (EOFError, OSError, asyncio.CancelledError):
        pass
    except Exception:
        logger.exception("Error handling connection")
    finally:
        try:
            conn.close()
        except Exception:
            pass


async def _search_with_wait(
    project: Project, req: SearchRequest
) -> AsyncIterator[SearchStreamResponse]:
    """Stream search response, waiting for ongoing indexing first."""
    yield IndexWaitingNotice()
    await project.wait_for_indexing_done()
    try:
        results = await project.search(
            query=req.query,
            languages=req.languages,
            paths=req.paths,
            limit=req.limit,
            offset=req.offset,
        )
        yield SearchResponse(
            success=True,
            results=results,
            total_returned=len(results),
            offset=req.offset,
        )
    except Exception as e:
        logger.exception("Error handling search request")
        yield ErrorResponse(message=str(e), traceback=traceback.format_exc())


async def _handle_doctor(
    req: DoctorRequest,
    registry: ProjectRegistry,
) -> AsyncIterator[DoctorStreamResponse]:
    """Run doctor checks sequentially, yielding results as they complete.

    When ``project_root`` is None, only the model check runs (global scope).
    When ``project_root`` is set, only project-specific checks run (file walk + index status).
    The CLI calls this twice — once without project, once with — so that global checks
    appear before project settings in the output.
    """
    if req.project_root is None:
        # Global-scope checks — two separate embed calls because indexing and
        # query may pass different kwargs (asymmetric embedding models), and
        # either side can fail independently (e.g. a malformed input_type).
        yield DoctorResponse(
            result=await _check_model(
                registry._embedder, label="indexing", params=registry.indexing_params
            )
        )
        yield DoctorResponse(
            result=await _check_model(
                registry._embedder, label="query", params=registry.query_params
            )
        )
    else:
        # Project-scope checks
        yield DoctorResponse(result=await _check_file_walk(req.project_root))
        yield DoctorResponse(result=await _check_index_status(req.project_root))

    # Final marker
    yield DoctorResponse(
        result=DoctorCheckResult(name="done", ok=True, details=[], errors=[]),
        final=True,
    )


async def _check_model(
    embedder: Embedder | None,
    label: str,
    params: dict[str, Any],
) -> DoctorCheckResult:
    """Test the embedding model by embedding a short string using *params*.

    *label* appears in the check's name (e.g. ``"indexing"`` / ``"query"``) so
    users see which side of the config the result corresponds to.  Returns a
    failed result when the embedder is ``None`` (daemon running in no-settings
    mode).
    """
    name = f"Model Check ({label})"
    if embedder is None:
        return DoctorCheckResult(
            name=name,
            ok=False,
            details=[],
            errors=["Daemon has no global settings loaded. Run `ccc init` to set up."],
        )
    result = await check_embedding(embedder, params)
    params_detail = f"params: {params}" if params else "params: {} (no extra kwargs)"
    if result.error is None:
        return DoctorCheckResult(
            name=name,
            ok=True,
            details=[params_detail, f"Embedding dimension: {result.dim}"],
            errors=[],
        )
    return DoctorCheckResult(
        name=name,
        ok=False,
        details=[params_detail],
        errors=[result.error],
        traceback=result.traceback,
    )


async def _check_file_walk(project_root_str: str) -> DoctorCheckResult:
    """Walk project files and report counts + gitignore paths."""
    from pathlib import PurePath

    from .file_walk import build_matcher
    from .settings import load_project_settings

    project_root = Path(project_root_str)
    try:
        ps = load_project_settings(project_root)
    except FileNotFoundError as e:
        return DoctorCheckResult(name="File Walk", ok=False, details=[], errors=[str(e)])

    matcher = build_matcher(
        project_root,
        ps.include_patterns,
        ps.exclude_patterns,
        ps.max_file_size,
        respect_gitignore=ps.respect_gitignore,
    )

    counts_by_ext: dict[str, int] = {}
    gitignore_dirs: list[str] = []
    total = 0

    def _walk() -> None:
        nonlocal total
        for dirpath_str, dirnames, filenames in os.walk(project_root):
            dirpath = Path(dirpath_str)
            rel_dir = PurePath(dirpath.relative_to(project_root))
            if rel_dir != PurePath(".") and not matcher.is_dir_included(rel_dir):
                dirnames.clear()
                continue

            if ps.respect_gitignore and (dirpath / ".gitignore").is_file():
                gitignore_dirs.append(str(rel_dir))

            for fname in filenames:
                rel_path = rel_dir / fname if rel_dir != PurePath(".") else PurePath(fname)
                if matcher.is_file_included(rel_path):
                    total += 1
                    ext = PurePath(fname).suffix or "(no ext)"
                    counts_by_ext[ext] = counts_by_ext.get(ext, 0) + 1

    await asyncio.get_event_loop().run_in_executor(None, _walk)

    details = [f"Total matched files: {total}"]
    for ext, count in sorted(counts_by_ext.items(), key=lambda x: -x[1]):
        details.append(f"  {ext}: {count}")
    if not ps.respect_gitignore:
        details.append(".gitignore rules are off (respect_gitignore: false)")
    elif gitignore_dirs:
        details.append(f"Loaded .gitignore from: {', '.join(gitignore_dirs)}")

    return DoctorCheckResult(name="File Walk", ok=True, details=details, errors=[])


async def _check_index_status(project_root_str: str) -> DoctorCheckResult:
    """Check index status by querying target_sqlite.db directly."""
    from cocoindex.connectors import sqlite as coco_sqlite

    project_root = Path(project_root_str)
    db_path = target_sqlite_db_path(project_root)
    details = [f"Index: {format_path_for_display(db_path)}"]

    if not db_path.exists():
        details.append("Index not created yet.")
        return DoctorCheckResult(name="Index Status", ok=True, details=details, errors=[])

    try:
        conn = coco_sqlite.connect(str(db_path), load_vec=True)
        try:
            with conn.readonly() as db:
                total_chunks = db.execute("SELECT COUNT(*) FROM code_chunks_vec").fetchone()[0]
                file_rows = db.execute("SELECT DISTINCT file_path FROM code_chunks_vec").fetchall()
                total_files = len(file_rows)
                lang_rows = db.execute(
                    "SELECT language, COUNT(*) FROM code_chunks_vec GROUP BY language"
                ).fetchall()
                languages = {row[0]: row[1] for row in lang_rows}
        finally:
            conn.close()

        details.append(f"Chunks: {total_chunks}")
        details.append(f"Files: {total_files}")
        if languages:
            details.append("Languages:")
            for lang, count in sorted(languages.items(), key=lambda x: -x[1]):
                details.append(f"  {lang}: {count} chunks")
        return DoctorCheckResult(name="Index Status", ok=True, details=details, errors=[])
    except Exception as e:
        return DoctorCheckResult(name="Index Status", ok=False, details=details, errors=[str(e)])


async def _dispatch(
    req: Request,
    registry: ProjectRegistry,
    start_time: float,
    on_shutdown: Callable[[], None],
    settings_env_names: list[str],
    reaper: IdleReaper,
) -> (
    Response
    | AsyncIterator[IndexStreamResponse]
    | AsyncIterator[SearchStreamResponse]
    | AsyncIterator[DoctorStreamResponse]
):
    """Dispatch a request to the appropriate handler.

    Returns a single Response for most requests, or an AsyncIterator for
    streaming requests (IndexRequest, SearchRequest when waiting, DoctorRequest).
    """
    try:
        if isinstance(req, IndexRequest):
            project = await registry.get_project(req.project_root)
            return project.stream_index()

        if isinstance(req, SearchRequest):
            project = await registry.get_project(req.project_root)
            await project.ensure_indexing_started()

            if project.should_wait_for_indexing:
                return _search_with_wait(project, req)

            results = await project.search(
                query=req.query,
                languages=req.languages,
                paths=req.paths,
                limit=req.limit,
                offset=req.offset,
            )
            return SearchResponse(
                success=True,
                results=results,
                total_returned=len(results),
                offset=req.offset,
            )

        if isinstance(req, ProjectStatusRequest):
            project = await registry.get_project(req.project_root)
            await project.ensure_indexing_started()
            return project.get_status()

        if isinstance(req, DaemonStatusRequest):
            now = time.monotonic()
            return DaemonStatusResponse(
                version=__version__,
                uptime_seconds=now - start_time,
                projects=registry.list_projects(),
                idle_seconds=reaper.idle_seconds(now),
                idle_timeout_minutes=round(reaper.timeout / timedelta(minutes=1)),
            )

        if isinstance(req, RemoveProjectRequest):
            registry.remove_project(req.project_root)
            return RemoveProjectResponse(ok=True)

        if isinstance(req, StopRequest):
            on_shutdown()
            return StopResponse(ok=True)

        if isinstance(req, HeartbeatRequest):
            # A heartbeat's only effect is the connection itself, which the
            # accept path already recorded as activity.
            return HeartbeatResponse(ok=True)

        if isinstance(req, DaemonEnvRequest):
            from .protocol import DbPathMappingEntry
            from .settings import get_db_path_mappings

            return DaemonEnvResponse(
                env_names=sorted(os.environ.keys()),
                settings_env_names=settings_env_names,
                db_path_mappings=[
                    DbPathMappingEntry(source=str(m.source), target=str(m.target))
                    for m in get_db_path_mappings()
                ],
                host_path_mappings=[
                    DbPathMappingEntry(source=str(m.source), target=str(m.target))
                    for m in get_host_path_mappings()
                ],
            )

        if isinstance(req, DoctorRequest):
            return _handle_doctor(req, registry)

        return ErrorResponse(message=f"Unknown request type: {type(req).__name__}")
    except Exception as e:
        logger.exception("Error dispatching request")
        return ErrorResponse(message=str(e), traceback=traceback.format_exc())


# ---------------------------------------------------------------------------
# Daemon main
# ---------------------------------------------------------------------------

_P = ParamSpec("_P")
_T = TypeVar("_T")


class EmptyContextThreadPoolExecutor(ThreadPoolExecutor):
    """Thread pool whose worker threads start in an empty ``contextvars`` context.

    ``submit()`` starts a worker thread when no idle one is free. On free-threaded
    Python 3.14 (``sys.flags.thread_inherit_context``) that thread starts in a copy
    of the submitter's context and keeps it for its whole life. A copy taken inside
    a CocoIndex component references the project's CocoIndex environment, which is
    only released once nothing references it, so it would outlive the project and
    opening the project again in this process (as after ``ccc reset``) would fail.
    Submitting from an empty context gives worker threads the empty context they
    start with on GIL builds.
    """

    def submit(self, fn: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> Future[_T]:
        return contextvars.Context().run(super().submit, fn, *args, **kwargs)


class _RuntimeDirLock(NamedTuple):
    """A daemon's hold on the runtime dir's lock, from ``_lock_runtime_dir``."""

    # The open lock file, which holds the lock until ``_unlock_runtime_dir``.
    # None when the daemon runs without the lock, because of ``error``.
    file: BufferedWriter | None
    error: OSError | None = None


def _lock_runtime_dir() -> _RuntimeDirLock | None:
    """Take the exclusive daemon lock on the runtime dir, without waiting.

    Returns None when another daemon holds it. The OS drops the lock when its
    holder exits, so a crashed daemon never leaves it held; the file itself
    stays behind, which is harmless.

    Any other failure means the lock cannot be had here, such as ENOLCK from
    ``flock`` on NFS, where Linux emulates it with fcntl locks: the result
    then carries the error instead of a file, and the daemon runs without
    the lock, as daemons did before it existed.
    """
    try:
        # Never written, so on Windows (which locks from the file position)
        # every daemon locks the same byte, offset 0.
        lock_file = open(daemon_lock_path(), "ab")
    except OSError as e:
        return _RuntimeDirLock(file=None, error=e)
    try:
        if sys.platform == "win32":
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):  # held: flock / msvcrt.locking
        lock_file.close()
        return None
    except OSError as e:
        lock_file.close()
        return _RuntimeDirLock(file=None, error=e)
    return _RuntimeDirLock(file=lock_file)


def _unlock_runtime_dir(lock: _RuntimeDirLock) -> None:
    if lock.file is None:  # running without the lock
        return
    if sys.platform == "win32":
        msvcrt.locking(lock.file.fileno(), msvcrt.LK_UNLCK, 1)
    lock.file.close()


def _remove_pid_file_if_ours(pid_path: Path) -> None:
    """Remove the PID file unless another daemon has written its own there."""
    try:
        if pid_path.read_text().strip() == str(os.getpid()):
            pid_path.unlink(missing_ok=True)
    except Exception:
        pass


if sys.platform != "win32":  # Windows uses named pipes via Listener

    class _UnixListener:
        """POSIX stand-in for ``multiprocessing.connection.Listener`` that removes
        its socket file on ``close()`` only while the path still names it.

        The stdlib listener unlinks its address on ``close()`` unconditionally, so
        a displaced daemon shutting down would delete the socket a replacement
        daemon had since bound at the same path, cutting clients off from it
        (issue #288).
        """

        def __init__(self, path: str) -> None:
            # Take over the path from a crashed daemon's leftover socket file,
            # which would otherwise make bind() fail. No live daemon listens
            # there: the caller holds the runtime dir's lock, which a daemon
            # gives up only once it has closed its listener. (Unless the
            # filesystem cannot lock: then this can displace a live daemon,
            # as it always could before the lock.)
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            self._path = path
            self._sock = socket.socket(socket.AF_UNIX)
            try:
                self._sock.setblocking(True)
                self._sock.bind(path)
                self._sock.listen(1)  # same backlog as the stdlib Listener
            except OSError:
                self._sock.close()
                raise
            # A replacement binding the path in the instant between bind() and
            # this stat would be recorded as ours; bind() itself can't report the
            # file's identity, and the window is microseconds.
            self._identity = socket_identity(path)

        def accept(self) -> Connection:
            conn, _ = self._sock.accept()
            conn.setblocking(True)
            return Connection(conn.detach())

        def close(self) -> None:
            # Unlink while the socket is still open: an open socket pins its
            # inode, so a replacement's file can't have been given the same one.
            unlink_socket_if_owned(self._path, self._identity)
            # On Linux only shutdown() wakes a thread blocked in accept(); macOS
            # wakes it on close() and rejects shutdown() of a listening socket.
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._sock.close()


def run_daemon(
    *,
    idle_timeout: timedelta | None = None,
    idle_check_interval: timedelta = timedelta(minutes=1),
) -> None:
    """Main entry point for the daemon process (blocking).

    Sets up the listener, runs the asyncio event loop (``loop.run_forever``)
    to serve connections, and performs cleanup when shutdown is requested via
    ``StopRequest``, a signal (SIGTERM / SIGINT), or the idle timeout.

    Exits at once with ``DAEMON_ALREADY_RUNNING_EXIT_CODE`` when another
    daemon holds the runtime dir: two daemons there would both bind the
    socket path, and the one bound first would keep running unreachable.

    ``idle_timeout`` and ``idle_check_interval`` exist so tests can run a
    seconds-scale idle timeout in-process; production leaves them at their
    defaults and the timeout comes from ``daemon.idle_timeout_minutes`` in
    ``global_settings.yml`` (the dataclass default when the file is missing).
    """
    daemon_runtime_dir().mkdir(parents=True, exist_ok=True)

    # Before anything else: a second daemon must not load a model it will
    # never serve, or touch the PID file or last-exit marker of the daemon
    # that is running (or still starting) here. It exits without a word, as
    # its stderr is normally daemon.log. That log is not spared, though: the
    # client that started this process truncated it (start_daemon() opens it
    # with "w"), so what the running daemon had logged until then is gone,
    # replaced by NUL bytes once it logs again.
    runtime_lock = _lock_runtime_dir()
    if runtime_lock is None:
        sys.exit(DAEMON_ALREADY_RUNNING_EXIT_CODE)

    # Write the PID file at once. Until the socket is up, it is how `ccc
    # daemon stop` finds this daemon, and loading the settings and model
    # below can take long, or hang, while every daemon started here meanwhile
    # exits in this one's favor.
    pid_path = daemon_pid_path()
    pid_path.write_text(str(os.getpid()))
    try:
        # No-settings mode: start even when global_settings.yml is missing so the
        # client can complete its handshake, detect the mtime mismatch once
        # `ccc init` writes the file, and trigger a supervisor respawn. The
        # alternative (auto-creating defaults) would skip the interactive
        # provider/model picker in `ccc init`.
        settings_mtime_us = global_settings_mtime_us()  # None when file is missing
        embedder: Embedder | None
        indexing_params: dict[str, Any] = {}
        query_params: dict[str, Any] = {}
        clear_mps_cache_after_index = False
        handshake_warnings: list[str] = []
        missing_local_embeddings = False
        supervised = os.environ.get("COCOINDEX_CODE_DAEMON_SUPERVISED") == "1"
        daemon_settings = DaemonSettings()
        if user_settings_path().is_file():
            user_settings = load_user_settings()
            daemon_settings = user_settings.daemon
            missing_local_embeddings = (
                user_settings.embedding.provider == "sentence-transformers"
                and not is_sentence_transformers_installed()
            )
            if missing_local_embeddings:
                if supervised:
                    fix = (
                        "Install `cocoindex-code[full]` where your supervisor runs the "
                        "daemon (for Docker, use the `cocoindex/cocoindex-code:full` image)."
                    )
                else:
                    fix = (
                        "Install `cocoindex-code[full]` in the environment you use for ccc, "
                        "then run `ccc daemon restart` from that environment."
                    )
                handshake_warnings.append(f"The daemon is missing sentence-transformers. {fix}")
            settings_env_keys = list(user_settings.envs.keys())
            for key, value in user_settings.envs.items():
                os.environ[key] = value
            clear_mps_cache_after_index = configure_mps_environment(user_settings.embedding)
            # Resolve params BEFORE constructing the embedder so invalid configs
            # fail fast without paying the model-load cost.
            try:
                embedder_params = resolve_embedder_params(user_settings.embedding)
            except ValueError:
                logger.exception("Invalid embedder params in global_settings.yml")
                sys.exit(1)
            indexing_params = embedder_params.indexing
            query_params = embedder_params.query
            if embedder_params.used_backward_compat:
                handshake_warnings.append(
                    _build_backward_compat_warning(user_settings, user_settings_path())
                )
            embedder = create_embedder(user_settings.embedding, indexing_params=indexing_params)
        else:
            settings_env_keys = []
            embedder = None

        # Drop the previous daemon's graceful-exit marker so the marker always
        # refers to the most recent exit. Not before the settings and model have
        # loaded: a client of that daemon reconnecting meanwhile would find no
        # marker and take its graceful exit for a crash.
        clear_last_exit_marker()

        # Set up logging to file
        log_path = daemon_log_path()
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            handlers=[logging.FileHandler(str(log_path), mode="w"), logging.StreamHandler()],
            force=True,
        )

        logger.info("Daemon starting (PID %d, version %s)", os.getpid(), __version__)
        if runtime_lock.error is not None:
            logger.warning(
                "Could not lock %s (%s); running without it, so clients that start "
                "a daemon at the same moment may start two.",
                daemon_lock_path(),
                runtime_lock.error,
            )

        start_time = time.monotonic()
        registry = ProjectRegistry(
            embedder,
            indexing_params=indexing_params,
            query_params=query_params,
            clear_mps_cache_after_index=clear_mps_cache_after_index,
        )

        sock_path = daemon_socket_path()
        if sys.platform == "win32":
            listener = Listener(sock_path, family=connection_family())
        else:
            listener = _UnixListener(sock_path)
    except BaseException:
        # A start that failed gives up the runtime dir and leaves no PID file
        # behind: a later `ccc daemon stop` would signal whichever process
        # gets that PID next.
        _remove_pid_file_if_ours(pid_path)
        _unlock_runtime_dir(runtime_lock)
        raise
    logger.info("Listening on %s", sock_path)

    loop = asyncio.new_event_loop()
    loop.set_default_executor(EmptyContextThreadPoolExecutor())
    tasks: set[asyncio.Task[Any]] = set()

    reaper = IdleReaper(
        timeout=(
            idle_timeout
            if idle_timeout is not None
            else timedelta(minutes=daemon_settings.idle_timeout_minutes)
        ),
        supervised=supervised,
    )

    shutdown_reason: str | None = None

    def _request_shutdown(reason: str) -> None:
        """Trigger daemon shutdown — called by StopRequest, signal, or idle reaper.

        Records *reason* (first one wins) for the graceful-exit marker written
        during cleanup.
        """
        nonlocal shutdown_reason
        if shutdown_reason is None:
            shutdown_reason = reason
        loop.stop()

    def _spawn_handler(conn: Connection) -> None:
        reaper.record_activity()
        task = loop.create_task(
            handle_connection(
                conn,
                registry,
                start_time,
                lambda: _request_shutdown("stop_request"),
                settings_mtime_us,
                settings_env_keys,
                handshake_warnings,
                reaper,
                missing_local_embeddings=missing_local_embeddings,
            )
        )
        tasks.add(task)

        def _on_done(t: asyncio.Task[Any]) -> None:
            tasks.discard(t)
            # A finished handler is activity too — a long streaming request
            # (e.g. an index run) counts up to its end, not just its start.
            reaper.record_activity()

        task.add_done_callback(_on_done)

    async def _idle_reaper_loop() -> None:
        """Periodically check the idle predicate; trigger shutdown when it fires."""
        while True:
            await asyncio.sleep(idle_check_interval.total_seconds())
            if reaper.should_exit(
                now=time.monotonic(),
                active_handlers=len(tasks),
                indexing=registry.any_indexing(),
            ):
                logger.info(
                    "Idle for %.1fm (timeout %.1fm), shutting down",
                    reaper.idle_seconds() / 60,
                    reaper.timeout / timedelta(minutes=1),
                )
                _request_shutdown("idle_timeout")
                return

    reaper_task = loop.create_task(_idle_reaper_loop())

    # Handle signals for graceful shutdown
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _request_shutdown, "signal")
    except (RuntimeError, NotImplementedError):
        pass  # Not in main thread, or not supported on this platform (e.g. Windows)

    # Accept loop runs in a background thread; new connections are dispatched
    # to the event loop via call_soon_threadsafe.  On POSIX the loop exits when
    # listener.close() (called during shutdown) causes accept() to raise.  On
    # Windows, PipeListener.close() does not cancel an in-flight
    # ConnectNamedPipe wait, so shutdown additionally sets `shutting_down` and
    # wakes accept() with a dummy client connection; the accepted connection
    # (dummy or real) is dropped and the thread exits.
    shutting_down = threading.Event()

    def _accept_loop() -> None:
        while True:
            try:
                conn = listener.accept()
            except OSError:
                break
            if shutting_down.is_set():
                conn.close()
                break
            try:
                loop.call_soon_threadsafe(_spawn_handler, conn)
            except RuntimeError:  # loop already closed — shutdown race
                conn.close()
                break

    accept_thread = threading.Thread(target=_accept_loop, daemon=True)
    accept_thread.start()

    # --- Serve until shutdown ---
    try:
        loop.run_forever()
    finally:
        # 0. Record the graceful exit (idle timeout, StopRequest, signal).
        #    Written first so a client that races the rest of the cleanup
        #    already sees it. A crashed daemon never gets here — the marker's
        #    absence is how the client detects a crash.
        write_last_exit_marker(pid=os.getpid(), reason=shutdown_reason or "unknown")

        # 1. Stop accepting new connections and remove the socket file (if a
        #    replacement daemon hasn't taken over the path).  On Windows a
        #    blocked accept() holds an open pipe instance that listener.close()
        #    can't release (it only closes the queued next-instance handle),
        #    which would keep the named pipe alive after exit — wake it with a
        #    dummy connection so the accept thread closes it and exits.  POSIX
        #    doesn't need the wake-up (listener.close() makes accept() raise),
        #    but it's harmless there and keeps this path exercised on every
        #    platform rather than only on Windows CI.  If a replacement daemon
        #    owns the path, the wake-up reaches it instead: one extra
        #    connection, which only counts as activity there.  Then hand the
        #    runtime dir to the next daemon: a client that finds the socket
        #    gone starts one, which must not find the lock still held.
        shutting_down.set()
        try:
            Client(sock_path, family=connection_family()).close()
        except OSError:
            pass
        listener.close()
        _unlock_runtime_dir(runtime_lock)
        accept_thread.join(timeout=5)

        # 2. Cancel handler tasks (they may be blocked in run_in_executor)
        #    and the idle-reaper task.
        pending = [*tasks, reaper_task]
        for task in pending:
            task.cancel()
        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))

        # 3. Release project resources.
        registry.close_all()
        loop.close()

        # 4. Remove the PID file.
        _remove_pid_file_if_ours(pid_path)

        logger.info("Daemon stopped")

        # 5. Hard-exit to avoid slow Python teardown (torch, threadpool, etc.).
        #    All resources are already cleaned up above.  Only do this when
        #    running as the main entry point (not when the daemon is started
        #    in-process for testing).
        if threading.current_thread() is threading.main_thread():
            os._exit(0)
