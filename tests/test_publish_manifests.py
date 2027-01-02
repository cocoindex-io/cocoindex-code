"""Publishing manifests beyond the OMP set describe the same `ccc` and `ccc mcp`.

Glama (`glama.json`), the Agent Plugins standard that Codex reads (`plugin.json`,
`mcp.json`), the Gemini CLI extension (`gemini-extension.json`, `GEMINI.md`),
Cline's `llms-install.md` and the skill-only copy for the Claude plugin
directory (`plugins/cocoindex-code/`) all come from the root manifests and the
`ccc` skill. The directory copy also keeps to the directory's file rules: no
hooks or servers, no package-manager commands, a square icon with no metadata.
"""

from __future__ import annotations

import json
import re
import struct
import tomllib
import zlib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = REPO_ROOT / "plugins" / "cocoindex-code"
SKILL = REPO_ROOT / "skills" / "ccc"
# Text the Claude plugin directory flags as a "download-and-run" command.
LAUNCHERS = ("uv tool install", "pip install", "pipx", "uvx", "npx", "curl", "wget")
# Its automated review also refuses install steps, web addresses outside the manifest's
# ``homepage`` field, email addresses, and prose that names the README, the license or that
# field: naming them lifts the exemption those places have for web addresses.
POLICY_WORDS = ("install", "download", "http", "readme", "license", "homepage", "@")
# The directory copy of the skill says these without such words; it is otherwise the skill
# byte for byte (management.md's opening section aside, see below).
DIRECTORY_REWRITES: dict[str, tuple[tuple[str, str], ...]] = {
    "SKILL.md": (
        ("- **Installation**:", "- **Getting ccc**:"),
        ("for installation instructions", "for how to get it onto the machine"),
        ("For installation, initialization,", "For getting ccc onto the machine, initialization,"),
    ),
    "references/management.md": (("you've done a slim install", "you have the slim package"),),
    "references/settings.md": (
        (
            "[LiteLLM Embedding Models](https://docs.litellm.ai/docs/embedding/supported_embedding)",
            "LiteLLM's list of supported embedding models",
        ),
    ),
}
# Bytes inside a file that look like such a command.
LAUNCHER_BYTES = re.compile(
    rb"curl|wget|bash|/bin/|sh -c|\|\s*sh\b|eval|exec |python|perl |powershell|chmod|http",
    re.IGNORECASE,
)


def _json(path: Path) -> dict[str, Any]:
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), path
    return loaded


def _claude_plugin() -> dict[str, Any]:
    return _json(REPO_ROOT / ".claude-plugin" / "plugin.json")


def _mcp_server() -> dict[str, Any]:
    server = _json(REPO_ROOT / ".mcp.json")["mcpServers"]["cocoindex-code"]
    assert isinstance(server, dict)
    return server


def _rewritten(name: str) -> str:
    """The skill file as the directory copy must say it."""
    text = (SKILL / name).read_text(encoding="utf-8")
    for old, new in DIRECTORY_REWRITES.get(name, ()):
        assert text.count(old) == 1, (name, old)
        text = text.replace(old, new)
    return text


def _skill_body() -> str:
    """The skill's Markdown without its front matter."""
    text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\n")
    return text.split("---\n", 2)[2].lstrip("\n")


def _words_outside_code_blocks(markdown: str) -> list[str]:
    prose = re.sub(r"```.*?```", " ", markdown, flags=re.DOTALL)
    return prose.split()


def _json_blocks(markdown: str) -> list[dict[str, Any]]:
    blocks = re.findall(r"```json\n(.*?)```", markdown, flags=re.DOTALL)
    loaded = [json.loads(block) for block in blocks]
    assert all(isinstance(block, dict) for block in loaded)
    return loaded


def test_glama_manifest_names_the_maintainers() -> None:
    glama = _json(REPO_ROOT / "glama.json")
    assert glama["$schema"] == "https://glama.ai/mcp/schemas/server.json"
    maintainers = glama["maintainers"]
    assert {"badmonster0", "georgeh0"} <= set(maintainers)
    assert all(re.fullmatch(r"[a-z0-9-]+", login) for login in maintainers)


def test_agent_plugins_manifests_match_the_claude_plugin() -> None:
    plugin = _json(REPO_ROOT / "plugin.json")
    claude = _claude_plugin()
    assert plugin["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
    assert plugin["name"] == claude["name"]
    assert plugin["version"] == claude["version"]
    assert plugin["license"] == claude["license"]
    assert plugin["author"]["email"] == claude["author"]["email"]
    mcp = _json(REPO_ROOT / "mcp.json")
    assert mcp["$schema"] == "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
    assert mcp["mcpServers"] == {"cocoindex-code": {"type": "stdio", **_mcp_server()}}


def test_gemini_extension_runs_ccc_mcp_with_the_skill_as_context() -> None:
    extension = _json(REPO_ROOT / "gemini-extension.json")
    assert extension["name"] == "cocoindex-code"
    assert extension["version"] == _claude_plugin()["version"]
    assert extension["mcpServers"] == _json(REPO_ROOT / ".mcp.json")["mcpServers"]
    context = REPO_ROOT / extension["contextFileName"]
    assert context.name == "GEMINI.md"
    # The context file is the skill, with its links resolved from the repository root.
    expected = _skill_body().replace("(references/", "(skills/ccc/references/")
    assert context.read_text(encoding="utf-8") == expected


def test_llms_install_matches_the_package_and_the_mcp_entry() -> None:
    text = (REPO_ROOT / "llms-install.md").read_text(encoding="utf-8")
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    minimum_python = pyproject["project"]["requires-python"].removeprefix(">=")
    assert f"Python {minimum_python} or later" in text
    assert "uv tool install --upgrade 'cocoindex-code[full]'" in text
    assert "pipx install 'cocoindex-code[full]'" in text
    assert "uv tool install --upgrade cocoindex-code\n" in text
    for command in ("ccc init", "ccc index", "ccc doctor", "ccc search", "ccc version"):
        assert command in text, command
    blocks = _json_blocks(text)
    assert blocks[0]["mcpServers"] == {"cocoindex-code": _mcp_server()}
    scripts = pyproject["project"]["scripts"]
    legacy = blocks[1]["mcpServers"]["cocoindex-code"]
    assert legacy["command"] in scripts
    assert legacy["args"] == ["serve"]
    assert "COCOINDEX_CODE_ROOT_PATH" in legacy["env"]


def test_readme_points_at_every_install_route() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "https://glama.ai/mcp/servers/cocoindex-io/cocoindex-code/badge" in readme
    assert "gemini extensions install https://github.com/cocoindex-io/cocoindex-code" in readme
    assert "https://agent-plugins.org/" in readme
    assert "plugins/cocoindex-code/" in readme


def test_directory_plugin_is_the_skill_alone() -> None:
    manifest = _json(DIRECTORY / ".claude-plugin" / "plugin.json")
    claude = _claude_plugin()
    assert manifest["name"] == claude["name"]
    assert manifest["version"] == claude["version"]
    assert manifest["license"] == claude["license"]
    assert manifest["author"] == {"name": claude["author"]["name"]}
    for key in ("hooks", "mcpServers", "commands", "agents", "lspServers"):
        assert key not in manifest, key
    assert not any(word in manifest["description"] for word in LAUNCHERS)
    assert not any(word in manifest["description"].lower() for word in POLICY_WORDS)
    links = {key for key, value in manifest.items() if isinstance(value, str) and "://" in value}
    assert links == {"homepage"}

    files = sorted(p.relative_to(DIRECTORY).as_posix() for p in DIRECTORY.rglob("*") if p.is_file())
    assert files == [
        ".claude-plugin/icon.png",
        ".claude-plugin/plugin.json",
        "LICENSE",
        "README.md",
        "skills/ccc/SKILL.md",
        "skills/ccc/references/management.md",
        "skills/ccc/references/settings.md",
    ]
    assert (DIRECTORY / "LICENSE").read_bytes() == (REPO_ROOT / "LICENSE").read_bytes()
    for name in ("SKILL.md", "references/settings.md"):
        assert (DIRECTORY / "skills" / "ccc" / name).read_text(encoding="utf-8") == _rewritten(name)
    # management.md shows package-manager commands at the top; the copy says the
    # same in prose and is otherwise the rewritten skill text.
    marker = "## Project Initialization"
    original = _rewritten("references/management.md")
    copy = (DIRECTORY / "skills" / "ccc" / "references" / "management.md").read_text(
        encoding="utf-8"
    )
    assert copy.split(marker, 1)[1] == original.split(marker, 1)[1]
    for path in DIRECTORY.rglob("*.md"):
        text = path.read_text(encoding="utf-8").lower()
        assert not any(word in text for word in LAUNCHERS), path
        assert not any(word in text for word in POLICY_WORDS), path


def test_directory_plugin_readme_and_icon() -> None:
    readme = (DIRECTORY / "README.md").read_text(encoding="utf-8")
    assert len(_words_outside_code_blocks(readme)) >= 40
    assert "cloud embedding" in readme  # what leaves the machine, and when
    assert not any(word in readme.lower() for word in POLICY_WORDS)

    icon = (DIRECTORY / ".claude-plugin" / "icon.png").read_bytes()
    assert icon[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(icon) < 2 * 1024 * 1024
    chunks: list[tuple[bytes, bytes]] = []
    position = 8
    while position < len(icon):
        (length,) = struct.unpack(">I", icon[position : position + 4])
        kind = icon[position + 4 : position + 8]
        body = icon[position + 8 : position + 8 + length]
        assert zlib.crc32(kind + body) == struct.unpack(">I", icon[position + 8 + length :][:4])[0]
        chunks.append((kind, body))
        position += 12 + length
    assert [kind for kind, _ in chunks if kind != b"IDAT"] == [b"IHDR", b"IEND"]
    width, height, depth, color_type = struct.unpack(">IIBB", chunks[0][1][:10])
    assert width == height
    assert 512 <= width <= 2048
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    pixels = zlib.decompress(b"".join(body for kind, body in chunks if kind == b"IDAT"))
    assert len(pixels) == height * (1 + width * channels * depth // 8)
    printable_runs = re.findall(rb"[\x20-\x7e]{3,}", icon)
    assert not [run for run in printable_runs if LAUNCHER_BYTES.search(run)]
