"""Finds the code embedded in a Vue single-file component (``.vue``).

A component mixes languages: ``<script>`` blocks, an HTML ``<template>``, script
expressions inside the template (``{{ total }}``, ``:rows="users"``,
``@click="save(row)"``) and ``<style>`` blocks. A grammar covers one language, so
:func:`split_vue` cuts the file into regions that can each be parsed on their own.

Blocks, tags and expressions are recognized the way ``@vue/compiler-sfc`` does it. The
compiler rejects a broken file, though, while a search should still cover the rest of
it: here a block that is never closed ends where the next one starts.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterator
from typing import NamedTuple

_SCRIPT_LANGUAGES = {
    "": "javascript",
    "js": "javascript",
    "jsx": "javascript",
    "ts": "typescript",
    "tsx": "tsx",
}

# The CSS grammar also covers `.scss` files.
_STYLE_LANGUAGES = dict.fromkeys(("", "css", "postcss", "scss"), "css")

VUE_LANGUAGES = ("html", "css", *dict.fromkeys(_SCRIPT_LANGUAGES.values()))
"""Every language a :class:`VueRegion` can have."""


class VueRegion(NamedTuple):
    """A stretch of a component written in one language."""

    language: str

    start: int
    """Char offset of ``code`` in the file."""

    code: str
    """The code to search: as many chars as the stretch of the file it stands for."""

    is_expression: bool = False
    """Whether ``code`` has to be parsed inside parentheses: ``{ a, b }`` is an object
    there, and a block of statements on its own."""


class VueComponent(NamedTuple):
    """What :func:`split_vue` found."""

    regions: list[VueRegion]
    """Ordered by start. The template's expressions lie inside its ``html`` region."""

    unsupported: list[str]
    """Opening tags of the scripts and templates in a language that can't be searched,
    e.g. ``<template lang="pug">``."""


def split_vue(source: str) -> VueComponent:
    """Split the text of a ``.vue`` file into regions of one language each."""
    scripts: list[VueRegion] = []
    markup: list[VueRegion] = []
    styles: list[VueRegion] = []
    expressions: list[_Expression] = []
    unsupported: list[str] = []
    for block in _iter_blocks(source):
        if block.expressions is not None:
            markup.append(_markup_region(source, block.start, block.end, block.expressions))
            expressions += block.expressions
        elif block.name == "script" and block.lang in _SCRIPT_LANGUAGES:
            language = _SCRIPT_LANGUAGES[block.lang]
            scripts.append(VueRegion(language, block.start, source[block.start : block.end]))
        elif block.name == "style" and block.lang in _STYLE_LANGUAGES:
            language = _STYLE_LANGUAGES[block.lang]
            styles.append(VueRegion(language, block.start, source[block.start : block.end]))
        elif block.name in ("script", "template"):
            # An unclosed quote can make the value of `lang` run on for many lines.
            lang = " ".join(block.lang[:20].split())
            unsupported.append(f'<{block.name} lang="{lang}">')

    # The compiler wants every script of a component in one language, and reads the
    # template's expressions in it.
    language = scripts[0].language if scripts else _SCRIPT_LANGUAGES[""]
    regions = scripts + markup + styles
    for e in expressions:
        code = source[e.start : e.end]
        regions.append(VueRegion(language, e.start, code, is_expression=not e.statements))
    regions = [region for region in regions if region.code.strip()]
    regions.sort(key=lambda region: region.start)
    return VueComponent(regions, unsupported)


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------

_VOID_TAGS = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)

_TAG_NAME = re.compile(r"[^\s/>]+", re.ASCII)
_ATTRIBUTE_GAP = re.compile(r"[\s/]*", re.ASCII)
# A quote that is never closed doesn't start a value, so it can't hide the rest of the file.
_ATTRIBUTE = re.compile(
    r"""
    (?P<name> [^\s/>] [^\s/>=]* )
    (?: \s* = \s* (?: "(?P<double>[^"]*)" | '(?P<single>[^']*)' | (?P<bare>[^\s"'>][^\s>]*) ) )?
    """,
    re.ASCII | re.VERBOSE,
)


class _Attribute(NamedTuple):
    name: str
    start: int
    value: str
    value_start: int


class _Tag(NamedTuple):
    """An opening tag."""

    name: str
    start: int
    end: int
    attributes: list[_Attribute]
    self_closing: bool


def _read_tag(source: str, start: int) -> _Tag:
    """Read the opening tag at ``source[start]``, a ``<`` followed by a letter."""
    name = _TAG_NAME.match(source, start + 1)
    assert name is not None
    attributes: list[_Attribute] = []
    pos = name.end()
    while True:
        gap = _ATTRIBUTE_GAP.match(source, pos)
        assert gap is not None  # may be empty
        pos = gap.end()
        if source.startswith(">", pos):
            return _Tag(name[0], start, pos + 1, attributes, "/" in gap[0])
        attribute = _ATTRIBUTE.match(source, pos)
        if attribute is None or source.startswith("</", pos):
            # The file ends, or the next tag starts, before this one is complete.
            return _Tag(name[0], start, pos, attributes, self_closing=False)
        kind = attribute.lastgroup or "name"
        value = "" if kind == "name" else attribute[kind]
        attributes.append(_Attribute(attribute["name"], pos, value, attribute.start(kind)))
        pos = attribute.end()


# ---------------------------------------------------------------------------
# Top-level blocks
# ---------------------------------------------------------------------------

_BLOCK_OR_COMMENT = re.compile(r"<(?:!--|[a-zA-Z])")


class _Block(NamedTuple):
    name: str
    lang: str

    start: int
    end: int
    """The code of the block: its content, and for a ``<template>`` also its own tags."""

    expressions: list[_Expression] | None
    """Set for a ``<template>`` written in HTML."""


def _iter_blocks(source: str) -> Iterator[_Block]:
    ahead = _Lookahead(source)
    template_unclosed = False
    pos = 0
    while found := _BLOCK_OR_COMMENT.search(source, pos):
        if found[0] == "<!--":
            comment_end = ahead.find(_MARKUP_END["<!--"], found.start() + 2)
            pos = comment_end.end() if comment_end else ahead.next_block(found.end())
            continue
        tag = _read_tag(source, found.start())
        name = tag.name.lower()
        lang = next((a.value for a in tag.attributes if a.name == "lang"), "")
        start, expressions, end = tag.end, None, None
        if name == "template" and lang in ("", "html"):
            start = tag.start
            unclosed_end = ahead.next_block(tag.end, after_template=True)
            # Reading to the end of the file for each of many unclosed templates would
            # take quadratic time, so only the first one gets to.
            limit = unclosed_end if template_unclosed else len(source)
            expressions, end = _read_template(source, tag, limit, ahead)
            if end is None:
                template_unclosed = True
                end = unclosed_end
                expressions = [e for e in expressions if e.end <= end]
        elif tag.self_closing:
            end = tag.end
        else:
            # Everything up to the closing tag is content, whatever it looks like:
            # "</script>" ends the script even inside a string.
            end = ahead.closing_tag(name, tag.end)
            if end is None:
                end = ahead.next_block(tag.end)
        yield _Block(name, lang, start, end, expressions)
        pos = end


# ---------------------------------------------------------------------------
# Looking ahead
# ---------------------------------------------------------------------------

_CLOSING_TAG = re.compile(r"</([^\s<>]+)", re.ASCII)
_BLOCK_AT_LINE_START, _BLOCK_AFTER_TEMPLATE = (
    re.compile(rf"^<(?:{names})(?=[\s/>])", re.ASCII | re.IGNORECASE | re.MULTILINE)
    for names in ("script|style|template", "script|style")
)


class _Lookahead:
    """Finds what comes next in the source, and remembers it: a broken file can ask over
    and over for something far away or absent, which would take quadratic time."""

    def __init__(self, source: str) -> None:
        self._source = source
        self._found: dict[re.Pattern[str], tuple[int, re.Match[str] | None]] = {}
        self._closing_tags: defaultdict[str, list[int]] = defaultdict(list)
        for tag in _CLOSING_TAG.finditer(source):
            self._closing_tags[tag[1].lower()].append(tag.start())

    def find(self, pattern: re.Pattern[str], pos: int) -> re.Match[str] | None:
        """The first match at or after ``pos``."""
        since, found = self._found.get(pattern, (len(self._source) + 1, None))
        if pos < since or (found and found.start() < pos):
            found = pattern.search(self._source, pos)
            self._found[pattern] = pos, found
        return found

    def closing_tag(self, name: str, pos: int) -> int | None:
        starts = self._closing_tags[name]
        index = bisect_left(starts, pos)
        return starts[index] if index < len(starts) else None

    def next_block(self, pos: int, *, after_template: bool = False) -> int:
        """Where something that is never closed ends."""
        # Inside a template, another one is a slot.
        pattern = _BLOCK_AFTER_TEMPLATE if after_template else _BLOCK_AT_LINE_START
        found = self.find(pattern, pos)
        return found.start() if found else len(self._source)


# ---------------------------------------------------------------------------
# Template
# ---------------------------------------------------------------------------

_MARKUP = re.compile(r"\{\{|<!--|<!\[CDATA\[|</\s*[a-zA-Z]|<[a-zA-Z/!?]", re.ASCII)
_END_TAG = re.compile(r"</\s*([^\s<>]+)[^<>]*>?", re.ASCII)

_INTERPOLATION_END = re.compile("}}")
_MARKUP_END = {
    "<!--": re.compile("-->"),
    "<![CDATA[": re.compile("]]>"),
    **dict.fromkeys(("</", "<!", "<?"), re.compile(">")),
}

# Elements whose content is text: nothing in it is a tag. (Not so in an <svg>, which isn't
# told apart here.)
_TEXT_TAGS = frozenset(("script", "style", "textarea", "title"))
_INTERPOLATED_TEXT_TAGS = frozenset(("textarea", "title"))


class _Expression(NamedTuple):
    start: int
    end: int
    interpolation: bool = False
    statements: bool = False


class _Template(NamedTuple):
    expressions: list[_Expression]

    end: int | None
    """The offset right after it; ``None`` if it isn't closed."""


def _read_template(source: str, root: _Tag, limit: int, ahead: _Lookahead) -> _Template:
    """Read the ``<template>`` opened by ``root``, looking for its end up to ``limit``."""
    expressions: list[_Expression] = []
    if root.self_closing:
        return _Template(expressions, root.end)
    open_tags = ["template"]
    open_count = Counter(open_tags)
    # len(open_tags) inside the outermost v-pre element
    v_pre_depth = 1 if _has_v_pre(root) else None
    pos: int | None = root.end
    while pos is not None and (markup := _MARKUP.search(source, pos, limit)):
        start = markup.start()
        if markup[0] == "{{":
            pos = markup.end()
            closing = ahead.find(_INTERPOLATION_END, pos)
            if v_pre_depth is None and closing and closing.end() <= limit:
                expressions.append(_Expression(pos, closing.start(), interpolation=True))
                pos = closing.end()
        elif markup[0] in _MARKUP_END:
            closing = ahead.find(_MARKUP_END[markup[0]], start + 2)  # "<!-->" is a comment
            pos = closing.end() if closing else None
        elif markup[0].startswith("</"):
            closing = _END_TAG.match(source, start)
            assert closing is not None
            pos = closing.end()
            name = closing[1].lower()
            if not open_count[name]:
                continue
            while (closed := open_tags.pop()) != name:  # elements inside left open
                open_count[closed] -= 1
            open_count[name] -= 1
            if not open_tags:
                return _Template(expressions, pos)
            if v_pre_depth is not None and len(open_tags) < v_pre_depth:
                v_pre_depth = None
        else:
            tag = _read_tag(source, start)
            pos = tag.end
            v_pre = _has_v_pre(tag)
            if v_pre_depth is None and not v_pre:
                for attribute in tag.attributes:
                    expressions.extend(_iter_directive_expressions(attribute))
            if tag.self_closing or tag.name in _VOID_TAGS:
                continue
            open_tags.append(tag.name.lower())
            open_count[open_tags[-1]] += 1
            if v_pre and v_pre_depth is None:
                v_pre_depth = len(open_tags)
            if tag.name in _TEXT_TAGS:
                pos = ahead.closing_tag(tag.name, tag.end)
                if v_pre_depth is None and tag.name in _INTERPOLATED_TEXT_TAGS:
                    end = limit if pos is None else min(pos, limit)
                    expressions.extend(_iter_interpolations(source, tag.end, end))
    return _Template(expressions, None)


def _has_v_pre(tag: _Tag) -> bool:
    return any(attribute.name == "v-pre" for attribute in tag.attributes)


def _iter_interpolations(source: str, start: int, end: int) -> Iterator[_Expression]:
    """The ``{{ … }}`` in ``source[start:end]``."""
    while (opening := source.find("{{", start, end)) >= 0:
        closing = source.find("}}", opening + 2, end)
        if closing < 0:
            return
        yield _Expression(opening + 2, closing, interpolation=True)
        start = closing + 2


_DIRECTIVE = re.compile(r"(v-[^:.]+|[:.@#])(?::?\[(.+?)\](?![^.]))?")
# `:id` without a value is short for `:id="id"`. (So is `:user-id` for
# `:user-id="userId"`, but that name is not in the file.)
_SAME_NAME = re.compile(r"(?:v-bind:|[:.])((?!\d)\w+)(?![^.])")
_FOR_SEPARATOR = re.compile(r"\s(?:in|of)\s+(?=\S)", re.ASCII)


def _iter_directive_expressions(attribute: _Attribute) -> Iterator[_Expression]:
    """The code in a directive such as ``v-if="ok"``, ``:rows="users"``, ``@click="save()"``
    or ``#cell="{ row }"``, including a dynamic argument: ``:[key]="value"``."""
    directive = _DIRECTIVE.match(attribute.name)
    if directive is None:
        return
    if directive[2]:
        yield _Expression(attribute.start + directive.start(2), attribute.start + directive.end(2))
    start, end = attribute.value_start, attribute.value_start + len(attribute.value)
    if start == attribute.start:  # no value
        if same_name := _SAME_NAME.match(attribute.name):
            yield _Expression(start + same_name.start(1), start + same_name.end(1))
    elif directive[1] == "v-for" and (separator := _FOR_SEPARATOR.search(attribute.value)):
        # `(user, index) in users`: the variables, then the list.
        yield _Expression(start, start + separator.start())
        yield _Expression(start + separator.end(), end)
    else:
        statements = attribute.name.startswith(("@", "v-on:"))  # `a = 1; save()`
        yield _Expression(start, end, statements=statements)


# In HTML text these are syntax errors, in an interpolation they are operators.
_MASKED_OPERATORS = str.maketrans("<>&", "\x7f" * 3)


def _markup_region(source: str, start: int, end: int, expressions: list[_Expression]) -> VueRegion:
    """The template as HTML, with its interpolations made plain text."""
    code: list[str] = []
    pos = start
    for e in expressions:
        if e.interpolation:
            code += source[pos : e.start], source[e.start : e.end].translate(_MASKED_OPERATORS)
            pos = e.end
    code.append(source[pos:end])
    return VueRegion("html", start, "".join(code))
