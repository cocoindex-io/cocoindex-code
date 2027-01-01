"""Tests for `ccc grep` over Vue single-file components.

A component is searched as several languages, so these check which code is found and
that every position refers to the `.vue` file. Broken files matter as much as valid
ones: a search runs over code that is being edited.
"""

from __future__ import annotations

import timeit
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cocoindex_code import grep as g
from cocoindex_code._vue import split_vue
from cocoindex_code.cli import app

runner = CliRunner()

COMPONENT = """\
<script setup lang="ts">
import { computed, ref } from 'vue'

const users = ref<User[]>([])
const total = computed(() => users.value.length)
</script>

<template>
  <section>
    <UserCard
      v-for="(user, index) in listUsers(filter)"
      :key="user.id"
      :style="{ color: pick(user), order: index }"
      @select="last = user; notify(user)"
    />
    <EmptyState v-if="total === 0" />
    <p>{{ format(total) }}</p>
  </section>
</template>

<style scoped>
p { color: red; }
</style>
"""


def grep(
    tmp_path: Path, source: str | bytes, pattern: str, *, languages: set[str] | None = None
) -> tuple[list[str], list[str]]:
    """Search one component. Returns the matches as ``line:column text`` and the
    warnings, and checks that the positions of each match agree with the file."""
    data = source.encode() if isinstance(source, str) else source
    path = tmp_path / "Component.vue"
    path.write_bytes(data)
    grep_run = g.Grep(
        g.GrepRequest(pattern, path, languages=frozenset(languages) if languages else None)
    )
    items: list[g.FileMatches | g.GrepWarning] = []
    grep_run.run(items.append)

    found: list[str] = []
    for fm in items:
        if isinstance(fm, g.GrepWarning):
            continue
        assert fm.source.encode() == data and fm.matches
        for match in fm.matches:
            for chunk in [*match.chunks, *(c for cs in match.captures.values() for c in cs)]:
                start, end = chunk.start, chunk.end
                assert fm.source[start.char_offset : end.char_offset] == chunk.text
                assert data[start.byte_offset : end.byte_offset].decode() == chunk.text
                for position in (start, end):
                    before = fm.source[: position.char_offset].split("\n")
                    assert (position.line, position.column) == (len(before), len(before[-1]) + 1)
            start = match.chunks[0].start
            found.append(f"{start.line}:{start.column} {match.chunks[0].text}")
    return found, [item.message for item in items if isinstance(item, g.GrepWarning)]


def matches(tmp_path: Path, source: str | bytes, pattern: str) -> list[str]:
    """The matches in a component that gives no reason for a warning."""
    found, warnings = grep(tmp_path, source, pattern)
    assert warnings == []
    return found


# ---------------------------------------------------------------------------
# What is searched
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        (r"const total = \X", ["5:1 const total = computed(() => users.value.length)"]),
        (r"computed(\(A*\))", ["5:15 computed(() => users.value.length)"]),
        (r"<EmptyState \*/>", ['16:5 <EmptyState v-if="total === 0" />']),
        (r"listUsers(\(A*\))", ["11:31 listUsers(filter)"]),
        (r"pick(\(A*\))", ["13:24 pick(user)"]),
        (r"notify(\(A*\))", ["14:29 notify(user)"]),
        (r"format(\(A*\))", ["17:11 format(total)"]),
        (r"\X === 0", ["16:23 total === 0"]),
        (r"color: red", ["22:5 color: red"]),
    ],
)
def test_script_markup_and_expressions(tmp_path: Path, pattern: str, expected: list[str]) -> None:
    assert matches(tmp_path, COMPONENT, pattern) == expected


@pytest.mark.parametrize(
    ("template", "pattern", "expected"),
    [
        # v-for: the variables, then the list.
        ('<i v-for="item in load(1)" />', r"load(\*)", ["load(1)"]),
        ('<i v-for="item of load(1)" />', r"load(\*)", ["load(1)"]),
        ('<i v-for="(a, i) in list" />', r"(\X, \Y)", ["(a, i)"]),
        ('<i v-for="item of a.b" />', r"\X.\Y", ["a.b"]),
        ('<i v-for="{ id, name } in list" />', r"{ id, \X }", ["{ id, name }"]),
        ('<i v-for="item" />', "item", ["item"]),  # still being typed
        # Slot props: destructuring, defaults and types parse.
        ('<A v-slot="{ row }" />', r"{ row }", ["{ row }"]),
        ('<A #cell="{ row, n = size(1) }" />', r"size(\*)", ["size(1)"]),
        ('<A v-slot:cell="{ row }: Props" />', r"\X: \T", ["{ row }: Props"]),
        ('<A v-slot="{ id, user: { name } }" />', r"{ \X, \Y }", ["{ id, user: { name } }"]),
        # Events take statements or an expression.
        ('<A @click="a = 1; b(2)" />', r"b(\*)", ["b(2)"]),
        ('<A @click="a = 1; b(2)" />', r"a = \X", ["a = 1"]),
        ('<A v-on:click.once="a = 1; b(2)" />', r"a = \X", ["a = 1"]),
        ('<A @click="function (e) { b(e) }" />', r"b(\*)", ["b(e)"]),
        ("<A @click=\"async (e) => await b(e, 'x')\" />", r"b(\*)", ["b(e, 'x')"]),
        ('<A v-on="{ down: b(1), up: b(2) }" />', r"b(\*)", ["b(1)", "b(2)"]),
        # Everything else takes an expression.
        ('<A v-if="a in b" />', r"\X in \Y", ["a in b"]),
        ('<A v-bind="attrs" />', "attrs", ["attrs"]),
        ('<A :a="{ b: c(1), d }" />', r"{ \* }", ["{ b: c(1), d }"]),
        ('<A .prop="b(1)" />', r"b(\*)", ["b(1)"]),
        ('<A v-custom:arg.mod="b(1)" />', r"b(\*)", ["b(1)"]),
        ("<A :a=b(1) />", r"b(\*)", ["b(1)"]),
        ('<A :a="{ b, c }" />', r"{ \X }", []),  # one node between the braces, not a block
        ('<A :a="(b) => { c() } // why" />', r"(\*) => \X", ["(b) => { c() } // why"]),
        ('<A\n  :a="\n    b(\n      1\n    )\n  "\n/>', r"b(\*)", ["b(\n      1\n    )"]),
        # Dynamic arguments are code too.
        ('<A :[key]="b" />', r"\X", ["key", "b"]),
        ('<A :[a[0]]="b" />', r"\X[0]", ["a[0]"]),
        ('<A v-slot:[name(1)].x="b" />', r"name(\*)", ["name(1)"]),
        # A binding without a value is the variable of the same name.
        ("<A :b :c.prop v-bind:d .e />", r"\X", ["b", "c", "d", "e"]),
        ("<A :b='' :d-e :1 :f:g v-bind />", r"\X", []),
        ("<A :b/>", "b", ["b"]),
        # ">" and tags inside a value don't end the tag.
        ('<A :a="b > c" :d="e(\'</p>\')" />', r"e(\*)", ["e('</p>')"]),
        # Plain attributes and names are not code.
        ('<A a="b" v-else v-slot:c #d @e :[f] />', r"\X", ["f"]),
        ("{{ a < b && c(1) }}", r"c(\*)", ["c(1)"]),
        ("{{ `</template>` }}{{ c(1) }}", r"c(\*)", ["c(1)"]),
        ("{{}}{{ }}{{ c }}", r"\X", ["c"]),
        ("{{ { a, b: c } }}", r"{ a, \X }", ["{ a, b: c }"]),
        ("<textarea>{{ c(1) }}<b :a='c(2)'></textarea>", r"c(\*)", ["c(1)"]),
        ("<title>{{ c(1) }}{{ c(2) </title>{{ c(3) }}", r"c(\*)", ["c(1)", "c(3)"]),
        # v-pre switches directives and interpolation off, for the element and its content.
        ('<p v-pre :a="c(1)"><b :a="c(1)">{{ c(1) }}</b></p>{{ c(2) }}', r"c(\*)", ["c(2)"]),
        ("<p v-pre><p>{{ c(1) }}</p>{{ c(1) }}</p>{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<img v-pre><b v-pre />{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<p v-pre><b </ p>{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<Card v-pre / a>{{ c(1) }}</Card>{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<textarea v-pre>{{ c(1) }}</textarea>{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<!-- {{ c(1) }} --><!-->{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<p v-pre><b v-pre /><i v-pre></i>{{ c(1) }}</p>{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<![CDATA[ > {{ c(1) }} ]]>{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<!x {{ c(1) }}><?x {{ c(1) }}></ {{ c(1) }}>{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<b></i></b ></p>{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<b><i></b></i></b>{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<b / >{{ c(2) }}", r"c(\*)", ["c(2)"]),
        ("<Textarea><b :a='c(1)' /></Textarea>", r"c(\*)", ["c(1)"]),  # a component
    ],
)
def test_template_expressions(
    tmp_path: Path, template: str, pattern: str, expected: list[str]
) -> None:
    source = f'<template><div>{template}</div></template>\n<script lang="ts"></script>\n'
    found, warnings = grep(tmp_path, source, pattern, languages={"typescript"})
    assert [text.split(" ", 1)[1] for text in found] == expected
    assert warnings == []


def test_match_never_includes_code_that_is_not_in_the_file(tmp_path: Path) -> None:
    # An expression is parsed inside parentheses.
    source = '<template><A #x="{ a }" :b="c" @d="e" /></template>'
    assert matches(tmp_path, source, r"(\X)") == []
    found, _ = grep(tmp_path, source, r"\X", languages={"javascript"})
    assert found == ["1:18 { a }", "1:20 a", "1:29 c", "1:36 e"]


def test_interpolation_is_text_to_a_markup_pattern(tmp_path: Path) -> None:
    source = "<template><p>{{ a && b < c }}</p><p>{{ a }}</p></template>"
    assert matches(tmp_path, source, r"<p>\X</p>") == [
        "1:11 <p>{{ a && b < c }}</p>",
        "1:34 <p>{{ a }}</p>",
    ]
    source = '<template><A :a="b > c" /></template>'
    assert matches(tmp_path, source, '<A :a="b > c" />') == ['1:11 <A :a="b > c" />']


def test_one_place_is_reported_once(tmp_path: Path) -> None:
    # `save` is both the text of the attribute and an expression.
    source = '<template><b title="save" @click="save">save</b></template>'
    assert matches(tmp_path, source, "save") == ["1:21 save", "1:35 save", "1:41 save"]


@pytest.mark.parametrize(
    ("script", "language"),
    [
        ("<script>", "javascript"),
        ('<script lang="js">', "javascript"),
        ('<script lang="jsx">', "javascript"),
        ("<script setup lang=ts>", "typescript"),
        ('<script lang="tsx">', "tsx"),
        ("<script\n  setup\n  lang='ts'\n>", "typescript"),
        ("<Script Setup lang = 'ts' >", "typescript"),
        ("<SCRIPT lang='ts'>", "typescript"),
    ],
)
def test_script_language_also_applies_to_expressions(
    tmp_path: Path, script: str, language: str
) -> None:
    source = f"<template>{{{{ f(1) }}}}</TEMPLATE>\n{script}f(2)</Script >\n<docs>f(3)</docs>"
    for selected in ("html", "javascript", "typescript", "tsx", "vue"):
        found, _ = grep(tmp_path, source, r"f(\*)", languages={selected})
        assert len(found) == (2 if selected in (language, "vue") else 0), selected


def test_two_scripts(tmp_path: Path) -> None:
    source = (
        '<script lang="ts">\nexport const a = f(1)\n</script>\n'
        '<script setup lang="ts">\nconst b = f(2)\n</script>\n'
    )
    assert matches(tmp_path, source, r"f(\*)") == ["2:18 f(1)", "5:11 f(2)"]


def test_nested_templates(tmp_path: Path) -> None:
    source = (
        "<template>\n<A>\n<template #a><b>{{ f(1) }}</template>\n"
        "<template #b />\n</A>\n{{ f(2) }}\n</template>\n<docs>{{ f(3) }}</docs>\n"
    )
    assert matches(tmp_path, source, r"f(\*)") == ["3:20 f(1)", "6:4 f(2)"]
    root, slot = matches(tmp_path, source, r"<template \*>\*</template>")
    assert root == "1:1 " + source[: source.index("\n<docs>")]
    assert slot == "3:1 <template #a><b>{{ f(1) }}</template>"


def test_styles(tmp_path: Path) -> None:
    source = (
        "<style>\n.a { color: red; &:hover { width: calc(1px + var(--gap)) } }\n</style>\n"
        "<style lang='postcss' module>.b::after { content: '→'; color: v-bind(tone) }</style>\n"
        '<style lang="css">\n@media (width > 9px) { .c { color: blue } }\n</style>\n'
        "<style lang='less'>.d { color: green }</style>\n"
        "<script lang='ts'>f(1)</script>\n"
        "<style lang='scss'>.e { @include f($gap); color: gold }</style>\n"
        "<template><p style='color: pink' :class='g<T>(1)' /></template>\n"
    )
    assert matches(tmp_path, source, r"color: \X") == [
        "2:6 color: red",
        "4:56 color: v-bind(tone)",
        "6:29 color: blue",
        "10:43 color: gold",
    ]
    assert matches(tmp_path, source, r"@include \X") == ["10:25 @include f($gap)"]
    assert matches(tmp_path, source, r"var(\X)") == ["2:46 var(--gap)"]
    assert matches(tmp_path, source, r"g<\T>(1)") == ["11:42 g<T>(1)"]
    found, _ = grep(tmp_path, source, r"\F(\(A*\))", languages={"css"})
    assert "4:63 v-bind(tone)" in found
    assert not any(text.startswith(("8:", "9:", "11:")) for text in found)


def test_language_filter_excludes_other_code(tmp_path: Path) -> None:
    found, _ = grep(tmp_path, COMPONENT, r"\X", languages={"html"})
    assert "9:3" in {text.split(" ")[0] for text in found}
    assert not any(text.startswith(("4:", "5:")) for text in found)
    assert grep(tmp_path, COMPONENT, r"computed(\*)", languages={"python"}) == ([], [])


# ---------------------------------------------------------------------------
# What is not searched
# ---------------------------------------------------------------------------


def test_block_in_another_language_warns_once(tmp_path: Path) -> None:
    source = '<template lang="pug">\np {{ f(1) }}\n</template>\n<script>f(2)</script>\n'
    for name in ("A.vue", "B.vue"):
        (tmp_path / name).write_text(source)
    (tmp_path / "C.vue").write_text('<script lang="coffee">f 1</script>\n{{ f }}')
    result = runner.invoke(app, ["grep", r"f(\*)", str(tmp_path)], catch_exceptions=False)
    assert result.exit_code == 0
    assert result.output.count("4| <script>f(2)</script>") == 2
    assert result.output.count('<template lang="pug"> blocks of .vue files are not searched') == 1
    assert "f(1)" not in result.output

    # No warning when the skipped blocks can't match either.
    result = runner.invoke(app, ["grep", r"absent(\*)", str(tmp_path)], catch_exceptions=False)
    assert result.output == "No matches found.\n"

    result = runner.invoke(app, ["grep", r"\X", str(tmp_path)], catch_exceptions=False)
    assert result.output.count('<script lang="coffee"> blocks of .vue files are not searched') == 1


@pytest.mark.parametrize(
    "source",
    [
        "",
        "\n",
        "<script></script>\n<template></template>\n",
        "<script setup />\n<template />\n",
        '<script src="./f.js"></script>\n',
        "<i18n>f(1)</i18n>\n<docs>\n<A :a='f(1)' />\n</docs>\n<style lang='sass'>f(1)</style>\n",
        "<!--\n<script>\nf(1)\n</script>\n-->\n",
        "f(1)\n",
    ],
)
def test_nothing_to_search(tmp_path: Path, source: str) -> None:
    assert matches(tmp_path, source, r"f(\*)") == []


@pytest.mark.parametrize(
    "source",
    [
        "<script>f(1)</script>",
        "<template>{{ f(1) }}</template>",
        '<template lang="html">{{ f(1) }}</template>',
        "<template v-pre><b></b>{{ f(0) }}</template><script>f(1)</script>",
        "<!--><script>f(1)</script>",
        "<template />{{ f(0) }}<script>f(1)</script>",
        '<script src="./f.js" />\nf(0)\n<script>f(1)</script>',
    ],
)
def test_only_one_block(tmp_path: Path, source: str) -> None:
    (found,) = matches(tmp_path, source, r"f(\*)")
    assert found.endswith(" f(1)")


def test_script_and_style_inside_the_template_are_not_code(tmp_path: Path) -> None:
    # The compiler drops them (it keeps those in an `<svg>`, which are not searched
    # either). Their content is text: no tags, no interpolation.
    source = (
        "<template><style>{{ f(1) }}<p></style><script>f(1)</template></script>"
        "{{ f(2) }}</template>"
    )
    assert matches(tmp_path, source, r"f(\*)") == ["1:74 f(2)"]


def test_closing_tag_in_a_string_ends_the_script(tmp_path: Path) -> None:
    # As in HTML and in the compiler: nothing in the script can hide "</script>".
    source = "<script>\nf(1)\nconst tag = '</script>'; f(2)\n// </script>\n"
    assert matches(tmp_path, source, r"f(\*)") == ["2:1 f(1)"]


# ---------------------------------------------------------------------------
# Broken files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("<script>\nf(1)\n", ["2:1 f(1)"]),
        (
            "<script>\nf(1)\n\n<template>\n<b :a='f(2)' />\n</template>\n",
            ["2:1 f(1)", "5:8 f(2)"],
        ),
        ("<script>\nf(1)\n<style>\nf(2)\n</style>\n", ["2:1 f(1)", "4:1 f(2)"]),
        ("<style>\nf(1)\n<script>\nf(2)\n", ["2:1 f(1)", "4:1 f(2)"]),
        ("<template>\n<b>{{ f(1) }}\n", ["2:7 f(1)"]),
        (
            "<template>\n<b>{{ f(1) }}\n<Style lang='less'>\n{{ f(0) }}\n</Style>\n",
            ["2:7 f(1)"],
        ),
        (
            "<template>\n<b>{{ f(1) }}\n\n<script>\nf(2)\n</script>\n",
            ["2:7 f(1)", "5:1 f(2)"],
        ),
        # Slots written without indentation belong to the template that isn't closed.
        (
            "<template>\n<A>\n<template #a>x</template>\n{{ f(1) }}\n<script>\nf(2)\n</script>\n",
            ["4:4 f(1)", "6:1 f(2)"],
        ),
        ("<template><textarea>{{ f(1) }}", ["1:24 f(1)"]),
        # A template that is closed can have such a line in it.
        ("<template>\n<script>\n</script>\n{{ f(1) }}\n</template>\n", ["4:4 f(1)"]),
        # The second template that isn't closed.
        (
            "<template>\n<script/>\n<template>\n{{ a\n<b :a='f(1)' />\n<script>\n'}}'\n</script>\n",
            ["5:8 f(1)"],
        ),
        # What follows the next block isn't part of the template.
        ("<template>\n<b>\n<script>\nf(2)\n</script>\n<docs>{{ f(3) }}</docs>\n", ["4:1 f(2)"]),
        # The quote runs on to the next one, which is in the script's tag.
        (
            '<template>\n{{ f(1) }}<b a="c>\n</template>\n<script lang="ts">\nf(2)\n</script>\n',
            ["2:4 f(1)", "5:1 f(2)"],
        ),
        # The quote is the last one in the file.
        ('<template>\n<b a="c>{{ f(1) }}</b>\n</template>\n<script>\nf(2)\n</script>\n', None),
        ("<template>\n{{ f(1)\n</template>\n<script>\nf(2)\n</script>\n", ["5:1 f(2)"]),
        ("<template>\n<!-- f(1)\n</template>\n<script>\nf(2)\n</script>\n", ["5:1 f(2)"]),
        ("<!-- f(1)\n<script>\nf(2)\n</script>\n", ["3:1 f(2)"]),
        (
            "<docs>\nf(0)\n<style>\nf(1)\n</style>\n<script>\nf(2)\n</script>\n",
            ["4:1 f(1)", "7:1 f(2)"],
        ),
        # Only a block's own tag at the start of a line ends the script.
        ("<script>\nf('<template>')\n<templates>f(2)", ["2:1 f('<template>')", "3:12 f(2)"]),
        ("<template>\n</b></template>\n<script>\nf(2)\n</script>\n", ["4:1 f(2)"]),
        ("<template><b </template>\n<script>\nf(2)\n</script>\n", ["3:1 f(2)"]),
        (
            "<template>\n</b\n<b :a='f(1)' />\n</template\n<script>\nf(2)\n",
            ["3:8 f(1)", "6:1 f(2)"],
        ),
        # A syntax error in one place leaves the others alone.
        (
            "<script>\nconst = (\n</script>\n<template>\n{{ a b ( }}{{ f(2) }}\n</template>\n",
            ["5:15 f(2)"],
        ),
    ],
)
def test_broken_component(tmp_path: Path, source: str, expected: list[str] | None) -> None:
    found = matches(tmp_path, source, r"f(\*)")
    if expected is None:
        assert "5:1 f(2)" in found
    else:
        assert found == expected


def test_component_cut_off_anywhere(tmp_path: Path) -> None:
    # Whatever was complete before the cut is still found.
    ends = {
        r"computed(\*)": COMPONENT.index("</script>"),
        r"<EmptyState \*/>": COMPONENT.index("<p>"),
        r"format(\*)": COMPONENT.index("</p>"),
    }
    for length in range(len(COMPONENT)):
        for pattern, end in ends.items():
            found = matches(tmp_path, COMPONENT[:length], pattern)
            assert found or length < end, (pattern, COMPONENT[:length][-20:])


def test_unclosed_quote_in_lang_is_reported_briefly(tmp_path: Path) -> None:
    source = '<script lang="ts>\nconst a = 1\nconst b = f(1)\nimport c from "c"\n</script>\n'
    found, warnings = grep(tmp_path, source, r"f(\*)")
    assert found == []
    (warning,) = warnings
    assert warning.startswith('<script lang="ts> const a = 1 cons"> blocks')


# ---------------------------------------------------------------------------
# Files as they are on disk
# ---------------------------------------------------------------------------


def test_positions_with_crlf_bom_and_wide_characters(tmp_path: Path) -> None:
    source = (
        "\ufeff<script>f('Привет')</script>\r\n"
        "<template>\r\n"
        "  <b title='🙂 да'>🙂 {{ f('é') }}</b> {{ 'ж' + f(1) }}\r\n"
        "</template>\r\n"
    )
    assert matches(tmp_path, source, r"f(\X)") == ["1:10 f('Привет')", "3:24 f('é')", "3:47 f(1)"]


def test_file_that_is_not_utf8_is_skipped(tmp_path: Path) -> None:
    source = "<script>f('Привет')</script>"
    assert matches(tmp_path, source.encode("cp1251"), r"f(\*)") == []
    assert matches(tmp_path, source.encode("utf-16"), r"f(\*)") == []


def test_unreadable_file_warns(tmp_path: Path) -> None:
    target = g._VueTarget(tmp_path, "adir", {"html": g.CodePattern("x", language="html")})
    (warning,) = g._match_vue_file(target)
    assert isinstance(warning, g.GrepWarning)
    assert "cannot read adir" in warning.message


def test_malformed_pattern_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "A.vue").write_text(COMPONENT)
    result = runner.invoke(app, ["grep", r"\(/[/\)", str(tmp_path)], catch_exceptions=False)
    assert result.exit_code == 1
    assert "did not compile for any of the languages found" in result.output


def test_vue_mapped_to_another_language(tmp_path: Path) -> None:
    (tmp_path / ".cocoindex_code").mkdir()
    (tmp_path / ".cocoindex_code" / "settings.yml").write_text(
        "include_patterns: ['**/*.vue', '**/*.component']\n"
        "language_overrides: [{ext: vue, lang: html}, {ext: component, lang: Vue}]\n"
    )
    for name in ("A.vue", "B.component"):
        (tmp_path / name).write_text("<script>f(1)</script>")
    result = runner.invoke(app, ["grep", r"f(\*)", str(tmp_path)], catch_exceptions=False)
    assert "B.component" in result.output
    assert "A.vue" not in result.output


@pytest.mark.parametrize(
    "parts",  # the start of the file, what is repeated, and the end
    [
        ("<template>\n", '<p :a="f(1)">{{ f(2) }}</p>\n'),
        ("<template>\n", "{{ "),
        ("<template>\n", "<b>"),
        ("<template>\n", "</b>"),
        ("<template>\n", "<b v-pre>"),
        ("<template>\n", "<b a=\"'"),
        ("<template>\n", "</</"),
        ("<template>\n", '<b v-for="' + " " * 50 + '">'),
        ("", "<docs>\n<script>\n"),
        ("", "<!--\n<script/>\n"),
        ("", "<template>\n"),
        ("", "<template></template>\n"),
        ("", "<template>{{</template>\n"),
        ("", "<template><!--\n<script/>\n"),
        ("", "<template><title>\n<script/>\n", "</title>"),
        ("<template>\n<script/>\n", "<template></template>\n"),
        ("<template>\n<script/>\n", "<template>{{\n<script/>\n", "}}"),
    ],
)
def test_splitting_takes_linear_time(parts: tuple[str, ...]) -> None:
    start, unit, *end = parts

    def seconds(size: int, times: int) -> float:
        source = "".join([start, unit * (size // len(unit)), *end])
        return min(timeit.repeat(lambda: split_vue(source), number=times, repeat=3))

    # 16 files against one that is 16 times larger: the same work when it is linear, and
    # 8 to 16 times more when it is quadratic, on any machine.
    assert seconds(320_000, 1) < 4 * seconds(20_000, 16)
