r"""``ccc grep`` — by-example structural code search over files.

Unlike ``ccc search`` (semantic, needs the index + daemon + embeddings), ``grep``
runs entirely locally: it compiles a structural pattern (cocoindex ``code_match``)
once per language, walks the matching source files, and matches them in parallel.
No index or daemon is required.

Patterns use the ``\`` sigil for metavariables, e.g. ``def \NAME(\(ARGS*\)):`` or
``foo(\(ARGS*\))``. See the cocoindex code_match design for the full syntax.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import click
from cocoindex.ops.code import CodeMatch, CodePattern
from cocoindex.ops.text import detect_code_language
from cocoindex.resources.chunk import Chunk, TextPosition
from cocoindex.resources.file import PatternFilePathMatcher

from ._vue import VUE_LANGUAGES, VueRegion, split_vue
from .file_walk import build_matcher, find_git_root, iter_included_files
from .settings import (
    DEFAULT_EXCLUDED_PATTERNS,
    DEFAULT_INCLUDED_PATTERNS,
    find_project_root,
    load_project_settings,
)

# A trivial, always-valid pattern (a bare identifier) used to probe whether a
# language is structurally matchable, independent of the user's pattern.
_PROBE_PATTERN = "x"


@dataclass(frozen=True, slots=True)
class GrepWarning:
    """A non-fatal problem surfaced during a grep — a file that couldn't be read,
    or a supported language the pattern failed to compile for. grep keeps going;
    the CLI prints these to stderr."""

    message: str

    language: str | None = None
    """Set when this is a per-language pattern-compile failure (so :class:`Grep` can
    tell whether the pattern is unusable for *every* language it tried)."""


@dataclass(frozen=True, slots=True)
class FileMatches:
    """Every match found in one file."""

    path: str
    """Display path, mirroring the root passed to grep (e.g. ``src/a.py`` or
    ``/tmp/x/a.py``)."""

    source: str
    """Full file content — kept so the renderer can show context around each match."""

    matches: list[CodeMatch]
    """Matches in source order (at least one)."""


@dataclass(frozen=True, slots=True)
class GrepRequest:
    """A grep invocation."""

    pattern: str
    root: Path
    """File or directory to search."""

    languages: frozenset[str] | None = None
    """Restrict to these languages (lowercased canonical names); ``None`` = all. ``vue``
    selects all the code in ``.vue`` files, ``typescript`` also the TypeScript in them."""

    path_glob: str | None = None
    """Extra include glob (globset syntax) on the project-relative path; ``None`` = all."""


@dataclass(frozen=True, slots=True)
class _Target:
    path: Path
    display: str
    pattern: CodePattern


@dataclass(frozen=True, slots=True)
class _VueTarget:
    """A Vue component: its code is in several languages, known only once it is read."""

    path: Path
    display: str
    patterns: dict[str, CodePattern]
    """By language; code in a language that isn't here is not searched."""


# ---------------------------------------------------------------------------
# Per-language pattern compilation
# ---------------------------------------------------------------------------


@functools.cache
def _is_match_supported(language: str) -> bool:
    """Whether code_match can structurally match ``language``.

    Probes with a trivial always-valid pattern so the answer doesn't depend on
    the user's pattern. Cached across the process.
    """
    try:
        CodePattern(_PROBE_PATTERN, language=language)
        return True
    except ValueError:
        return False


class _PatternCompiler:
    r"""Compiles one pattern per language on demand, caching the result.

    code_match patterns are language-bound (compiled against a grammar's token
    table), so we keep one compiled :class:`CodePattern` per language and reuse it
    across every file of that language. A language maps to ``None`` (its files are
    skipped) when either code_match can't match it at all, or the pattern won't
    compile for it — the latter records a :class:`GrepWarning` once for that
    language, so the user learns why those files were skipped instead of the whole
    run aborting.
    """

    def __init__(self, pattern: str) -> None:
        self._pattern = pattern
        self._cache: dict[str, CodePattern | None] = {}
        self.warnings: list[GrepWarning] = []

    def for_language(self, language: str) -> CodePattern | None:
        if language not in self._cache:
            self._cache[language] = self._compile(language)
        return self._cache[language]

    def _compile(self, language: str) -> CodePattern | None:
        try:
            return CodePattern(self._pattern, language=language)
        except ValueError as e:
            # A *supported* language that won't compile the pattern is a real
            # problem to surface (once per language); an *unsupported* language is
            # an expected silent skip. `_is_match_supported` tells them apart,
            # independent of the user's pattern.
            if _is_match_supported(language):
                self.warnings.append(
                    GrepWarning(f"pattern invalid for {language}: {e}", language=language)
                )
            return None


# ---------------------------------------------------------------------------
# Target collection (which files to match, with which compiled pattern)
# ---------------------------------------------------------------------------


def _detect_language(path: Path, ext_overrides: dict[str, str]) -> str | None:
    """Language for ``path``: project extension override first, then auto-detect."""
    return ext_overrides.get(path.suffix) or detect_code_language(filename=path.name)


def _ext_overrides(project_root: Path | None) -> dict[str, str]:
    if project_root is None:
        return {}
    ps = load_project_settings(project_root)
    return {f".{lo.ext}": lo.lang for lo in ps.language_overrides}


def _target_for_file(
    abs_path: Path,
    display: str,
    ext_overrides: dict[str, str],
    req: GrepRequest,
    compiler: _PatternCompiler,
) -> _Target | _VueTarget | None:
    language = _detect_language(abs_path, ext_overrides)
    if language is None:
        return None
    if language.lower() == "vue":
        patterns = {
            embedded: cp
            for embedded in VUE_LANGUAGES
            if req.languages is None or not req.languages.isdisjoint(("vue", embedded))
            if (cp := compiler.for_language(embedded)) is not None
        }
        return _VueTarget(path=abs_path, display=display, patterns=patterns) if patterns else None
    if req.languages is not None and language.lower() not in req.languages:
        return None
    cp = compiler.for_language(language)
    if cp is None:
        return None
    return _Target(path=abs_path, display=display, pattern=cp)


def _resolve_file(
    abs_path: Path,
    display: str,
    ext_overrides: dict[str, str],
    req: GrepRequest,
    compiler: _PatternCompiler,
) -> Iterator[_Target | _VueTarget | GrepWarning]:
    """Yield any compile warning newly raised for this file's language, then the
    file's target if the pattern compiled for that language."""
    before = len(compiler.warnings)
    target = _target_for_file(abs_path, display, ext_overrides, req, compiler)
    yield from compiler.warnings[before:]
    if target is not None:
        yield target


def _iter_targets(
    req: GrepRequest, compiler: _PatternCompiler
) -> Iterator[_Target | _VueTarget | GrepWarning]:
    """Lazily resolve a request into the files to match, yielded as they're
    discovered (so matching can begin before the walk finishes), interleaved with
    each new per-language compile warning.

    Single source of truth with the indexer: the same include/exclude patterns and
    ``.gitignore`` rules decide which files belong to the project. Outside a project
    we fall back to the default source-file patterns.
    """
    root = req.root.resolve()

    if root.is_file():
        project_root = find_project_root(root.parent)
        yield from _resolve_file(
            root, req.root.as_posix(), _ext_overrides(project_root), req, compiler
        )
        return

    project_root = find_project_root(root)
    if project_root is not None:
        ps = load_project_settings(project_root)
        included, excluded = ps.include_patterns, ps.exclude_patterns
        max_file_size = ps.max_file_size
        ext_overrides = {f".{lo.ext}": lo.lang for lo in ps.language_overrides}
        base = project_root
    else:
        included = list(DEFAULT_INCLUDED_PATTERNS)
        excluded = list(DEFAULT_EXCLUDED_PATTERNS)
        ext_overrides = {}
        max_file_size = None
        # Anchor at the enclosing git repo so grepping a subdirectory still honors the
        # repo-root (and intervening) .gitignore; fall back to the target dir itself.
        base = find_git_root(root) or root

    matcher = build_matcher(base, included, excluded, max_file_size)
    path_filter = (
        PatternFilePathMatcher(included_patterns=[req.path_glob]) if req.path_glob else None
    )

    for abs_path, rel in iter_included_files(root, base, matcher):
        if path_filter is not None and not path_filter.is_file_included(rel):
            continue
        # Display paths mirror the root the user gave (e.g. "src/a.py", "/tmp/x/a.py"),
        # rather than always being cwd-relative.
        display = (req.root / abs_path.relative_to(root)).as_posix()
        yield from _resolve_file(abs_path, display, ext_overrides, req, compiler)


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


def _match_file(target: _Target) -> FileMatches | GrepWarning | None:
    """Match one file via code_match's ``match_file``: it reads the file and runs
    the prefilter in Rust — skipping the parse (and the Python-side read) for files
    that can't match — all with the GIL released, so a worker-thread pool scans many
    files truly in parallel.

    Returns ``None`` for a file that's binary, prefilter-rejected, or has no matches
    (a silent skip, like ``grep -I``); a :class:`GrepWarning` for an unreadable file.
    """
    try:
        fm = target.pattern.match_file(str(target.path))
    except OSError as e:
        return GrepWarning(f"cannot read {target.display}: {e}")
    if fm is None:
        return None  # binary, prefilter-rejected, or no matches
    matches = sorted(fm.matches, key=lambda m: m.chunks[0].start.byte_offset if m.chunks else 0)
    return FileMatches(path=target.display, source=fm.ast.source, matches=matches)


def _match_vue_file(target: _VueTarget) -> Iterator[FileMatches | GrepWarning]:
    """Match one Vue component: each region of it with the pattern for its language.

    Yields a :class:`GrepWarning` per block that can't be searched, then the matches.
    Skips a non-UTF-8 file silently, like :func:`_match_file`.
    """
    try:
        source = target.path.read_bytes().decode()
    except UnicodeDecodeError:
        return
    except OSError as e:
        yield GrepWarning(f"cannot read {target.display}: {e}")
        return
    if not any(pattern.might_match(source) for pattern in target.patterns.values()):
        return
    component = split_vue(source)
    for tag in component.unsupported:
        yield GrepWarning(f"{tag} blocks of .vue files are not searched")

    # An attribute value is matched as HTML and again as an expression: keep one of two
    # matches in the same place.
    matches: dict[tuple[int, int], CodeMatch] = {}
    origin = TextPosition(byte_offset=0, char_offset=0, line=1, column=1)
    for region in component.regions:
        origin = _advance(origin, source, region.start)
        pattern = target.patterns.get(region.language)
        if pattern is not None:
            for match in _match_region(pattern, region, origin, source):
                span = match.chunks[0]
                matches.setdefault((span.start.char_offset, span.end.char_offset), match)
    if matches:
        yield FileMatches(
            path=target.display,
            source=source,
            matches=sorted(matches.values(), key=lambda m: m.chunks[0].start.char_offset),
        )


def _advance(position: TextPosition, source: str, char_offset: int) -> TextPosition:
    """The position of ``char_offset``, counted from an earlier ``position``."""
    passed = source[position.char_offset : char_offset]
    newlines = passed.count("\n")
    return TextPosition(
        byte_offset=position.byte_offset + len(passed.encode()),
        char_offset=char_offset,
        line=position.line + newlines,
        column=len(passed) - passed.rfind("\n") if newlines else position.column + len(passed),
    )


def _match_region(
    pattern: CodePattern, region: VueRegion, origin: TextPosition, source: str
) -> Iterator[CodeMatch]:
    """Match a region that starts at ``origin``, with positions and text of the file."""
    # The closing parenthesis is on a new line in case the code ends in a "//" comment.
    prefix, suffix = ("(", "\n)") if region.is_expression else ("", "")
    lead = len(prefix)

    def in_file(position: TextPosition) -> TextPosition:
        first_line = position.line == 1
        return TextPosition(
            byte_offset=origin.byte_offset + position.byte_offset - lead,
            char_offset=origin.char_offset + position.char_offset - lead,
            line=origin.line + position.line - 1,
            column=origin.column + position.column - 1 - lead if first_line else position.column,
        )

    def chunks_in_file(chunks: list[Chunk]) -> list[Chunk]:
        spans = [(in_file(chunk.start), in_file(chunk.end)) for chunk in chunks]
        return [Chunk(source[s.char_offset : e.char_offset], s, e) for s, e in spans]

    for match in pattern.match_source(prefix + region.code + suffix):
        # The parentheses are not in the file: drop a match that includes them.
        if all(
            lead <= chunk.start.char_offset and chunk.end.char_offset <= lead + len(region.code)
            for chunk in match.chunks
        ):
            yield CodeMatch(
                kind=match.kind,
                chunks=chunks_in_file(match.chunks),
                captures={name: chunks_in_file(c) for name, c in match.captures.items()},
            )


class Grep:
    """A single grep run. :meth:`run` matches each file as it's listed and streams
    results as they complete. After ``run`` is exhausted, :attr:`unusable` /
    :attr:`failed_languages` report the compile verdict."""

    def __init__(self, req: GrepRequest) -> None:
        self._req = req
        self._compiler = _PatternCompiler(req.pattern)
        self._target_count = 0
        self._vue_warnings: dict[str, GrepWarning] = {}

    def run(self, emit: Callable[[FileMatches | GrepWarning], object]) -> None:
        """Match the request, calling ``emit`` with each file's matches and each
        compile warning the moment it's ready — *while the walk is still running*.

        Fully synchronous, no event loop: the walk runs on the calling thread and
        submits each file's match to a thread pool. ``match_file`` reads + prefilters
        + parses + matches in Rust with the GIL released, so the pool threads run
        truly in parallel — with the walk and with each other — and hand each result
        straight to ``emit`` as it finishes. ``run`` returns once the walk and every
        match are done; afterwards :attr:`unusable` / :attr:`failed_languages` hold the
        compile verdict.

        ``emit`` is called concurrently from the pool's worker threads (plus this
        thread, for warnings), so a consumer that does I/O must serialize it itself.
        """

        def _match(item: _Target | _VueTarget) -> None:
            if isinstance(item, _VueTarget):
                for vue_result in _match_vue_file(item):
                    if isinstance(vue_result, FileMatches) or self._is_new(vue_result):
                        emit(vue_result)
                return
            result = _match_file(item)
            if result is not None:  # None = binary / prefiltered / no match (skip)
                emit(result)

        with ThreadPoolExecutor() as pool:
            for item in _iter_targets(self._req, self._compiler):
                if isinstance(item, GrepWarning):
                    emit(item)
                else:
                    self._target_count += 1
                    pool.submit(_match, item)
            # ThreadPoolExecutor.__exit__ waits for every submitted match to finish.

    def _is_new(self, warning: GrepWarning) -> bool:
        """Whether this warning about a Vue component hasn't been given yet: many
        components can have the same kind of block that isn't searched. Threads race
        here, and ``setdefault`` is atomic."""
        return self._vue_warnings.setdefault(warning.message, warning) is warning

    @property
    def failed_languages(self) -> list[str]:
        """Supported languages the pattern would not compile for (valid once
        :meth:`run` is exhausted)."""
        return [w.language for w in self._compiler.warnings if w.language is not None]

    @property
    def unusable(self) -> bool:
        """The pattern compiled for *none* of the languages actually encountered — a
        supported language was found but every one rejected the pattern, so there was
        nothing to match. A target exists only for a file whose language compiled, so
        zero targets plus ≥1 failed language means unusable everywhere it was tried —
        distinct from "no matchable files found" (no failures). Valid once
        :meth:`run` is exhausted."""
        return bool(self.failed_languages) and self._target_count == 0


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _line_char_offsets(source: str) -> list[int]:
    """Char offset of the start of each line (index ``line - 1``)."""
    offsets = [0]
    for i, ch in enumerate(source):
        if ch == "\n":
            offsets.append(i + 1)
    return offsets


def _paint(text: str, color: bool, **style: object) -> str:
    if not color or not text:
        return text
    return click.style(text, **style)  # type: ignore[arg-type]


def _render_code_line(
    line_no: int,
    text: str,
    dim_pre_end: int,
    dim_post_start: int,
    width: int,
    color: bool,
) -> str:
    """One code line: dimmed ``line_no| `` gutter, then the text with the leading
    (before ``dim_pre_end``) and trailing (from ``dim_post_start``) context dimmed
    and the matched span shown normally."""
    pre = max(0, min(dim_pre_end, len(text)))
    post = max(pre, min(dim_post_start, len(text)))
    gutter = _paint(f"{line_no:>{width}}| ", color, fg="bright_black")
    if not color:
        return f"{gutter}{text}"
    before = _paint(text[:pre], color, dim=True)
    matched = text[pre:post]
    after = _paint(text[post:], color, dim=True)
    return f"{gutter}{before}{matched}{after}"


def _render_match(
    src_lines: list[str],
    offsets: list[int],
    match: CodeMatch,
    width: int,
    color: bool,
) -> list[str]:
    chunk = match.chunks[0]
    s_off, e_off = chunk.start.char_offset, chunk.end.char_offset
    s_line, e_line = chunk.start.line, chunk.end.line
    out: list[str] = []
    for line_no in range(s_line, e_line + 1):
        idx = line_no - 1
        text = src_lines[idx] if 0 <= idx < len(src_lines) else ""
        line_start = offsets[idx] if 0 <= idx < len(offsets) else 0
        dim_pre_end = (s_off - line_start) if line_no == s_line else 0
        dim_post_start = (e_off - line_start) if line_no == e_line else len(text)
        out.append(_render_code_line(line_no, text, dim_pre_end, dim_post_start, width, color))
    return out


def render_file(fm: FileMatches, *, color: bool) -> str:
    """Render one file's matches: the path, then each match's line range, with
    matches separated by a ``---`` line."""
    # Split on "\n" to keep line numbers aligned with the offsets below (which
    # count "\n"), then drop the trailing "\r" that CRLF files leave on each line.
    src_lines = [line.rstrip("\r") for line in fm.source.split("\n")]
    offsets = _line_char_offsets(fm.source)
    max_line = max((m.chunks[0].end.line for m in fm.matches if m.chunks), default=1)
    width = len(str(max_line))

    parts = [_paint(fm.path, color, fg="magenta", bold=True)]
    emitted = False
    for match in fm.matches:
        if not match.chunks:
            continue
        if emitted:
            parts.append(_paint("---", color, fg="bright_black"))
        parts.extend(_render_match(src_lines, offsets, match, width, color))
        emitted = True
    return "\n".join(parts)


def render_results(results: list[FileMatches], *, color: bool) -> str:
    """Render a list of per-file matches in the ``ccc grep`` output format, files
    separated by a blank line. The CLI streams with :func:`render_file` instead;
    this is the batch form (used in tests)."""
    return "\n\n".join(render_file(fm, color=color) for fm in results)
