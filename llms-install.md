# Installing CocoIndex Code (`ccc`) for an MCP client

CocoIndex Code is a local, AST-based semantic code search engine. Its `ccc` command indexes one repository at a time into a local database and answers searches from the shell, from a coding agent's skill, or over MCP (`ccc mcp`, stdio). With the default local embedding model nothing leaves the machine and no account is needed. This guide is the unattended version of the README's [Get Started](README.md#get-started) and [MCP Server](README.md#mcp-server) sections.

## Prerequisites

- Python 3.11 or later.
- [uv](https://docs.astral.sh/uv/getting-started/installation/) or [pipx](https://pipx.pypa.io/stable/installation/), to put the command line tool in an environment of its own.

## 1. Install the `ccc` command

Batteries included: local embeddings through `sentence-transformers`, no API key, about 1 GB of extra dependencies.

```bash
uv tool install --upgrade 'cocoindex-code[full]'
```

The same with pipx:

```bash
pipx install 'cocoindex-code[full]'
```

Slim alternative, without the local embedding model. It needs a LiteLLM-supported cloud embedding provider and that provider's API key.

```bash
uv tool install --upgrade cocoindex-code
```

Check that the command is on `PATH`:

```bash
ccc version
```

## 2. Initialize and index the repository

Run both commands from the root of the repository to index:

```bash
ccc init
ccc index
```

The first `ccc init` on a machine creates the user settings file `~/.cocoindex_code/global_settings.yml`. In a terminal it asks for the embedding provider and model. When stdin is not a terminal, the `[full]` install picks the default local model, `Snowflake/snowflake-arctic-embed-xs`, without asking. A slim install must name a LiteLLM model instead, for example:

```bash
ccc init --litellm-model openai/text-embedding-3-small
```

with the provider's API key (`OPENAI_API_KEY` for that model) in the environment or under `envs:` in `global_settings.yml`.

`ccc init` also writes the project settings `.cocoindex_code/settings.yml` (include and exclude patterns) and adds `.cocoindex_code/` to `.gitignore` when the directory is a git repository. `ccc index` builds the index through a local background daemon that starts on first use; later runs are incremental. The MCP server refreshes the index itself before a search, so one `ccc index` after `ccc init` is enough.

## 3. Configure the MCP server

The server speaks stdio. Start it with the repository, or any directory inside it, as the working directory: `ccc mcp` finds the project by walking up from there and exits with an error when the directory is not inside an initialized project. This is the entry that `claude mcp add cocoindex-code -- ccc mcp` and `codex mcp add cocoindex-code -- ccc mcp` register:

```json
{
  "mcpServers": {
    "cocoindex-code": {
      "command": "ccc",
      "args": ["mcp"]
    }
  }
}
```

For a client that cannot set the server's working directory, the package also installs the `cocoindex-code` command, whose `serve` subcommand takes the repository from `COCOINDEX_CODE_ROOT_PATH` and creates the project settings itself when they are missing (the user settings from step 2 are still required):

```json
{
  "mcpServers": {
    "cocoindex-code": {
      "command": "cocoindex-code",
      "args": ["serve"],
      "env": {
        "COCOINDEX_CODE_ROOT_PATH": "/absolute/path/to/the/repository"
      }
    }
  }
}
```

Either server exposes one tool, `search`: a natural-language `query` in, file paths with line ranges out. The README's MCP Tool Reference lists its other arguments (`limit`, `offset`, language and path filters, `refresh_index`).

## 4. Verify

```bash
ccc doctor
```

checks the user settings, the daemon, the embedding model (it runs a test embedding) and, inside a project, the file matching and the index status. A search from the shell then shows the same results the MCP tool returns:

```bash
ccc search where the configuration file is loaded
```

In the MCP client, the server `cocoindex-code` should list the `search` tool; a first call may take a few seconds while the daemon loads the embedding model. `ccc daemon status` shows the daemon that both the CLI and the server use.

## Upgrading

```bash
uv tool install --upgrade 'cocoindex-code[full]'
```

or `pipx upgrade cocoindex-code`. The daemon picks up the new version at its next start (`ccc daemon restart`).
