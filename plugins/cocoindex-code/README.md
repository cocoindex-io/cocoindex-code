# CocoIndex Code for Claude

This plugin adds the **ccc** skill to Claude. The skill teaches Claude to search the current codebase by meaning with the `ccc` command: it finds the code that handles a concept or behavior without knowing its exact names, keeps the index up to date as files change, and reads the matched lines in context. Searches return file paths and line ranges over AST-based chunks, so Claude reads less of the repository to find the right place.

## What it runs

The skill runs the `ccc` command line tool, which must already be set up on this machine. [The CocoIndex Code README](https://github.com/cocoindex-io/cocoindex-code#readme) explains how to get it. Claude owns the index for a project: it runs `ccc init` when a project has no index yet, `ccc index` or `ccc search --refresh` when the index may be stale, and `ccc search` to look things up. The index and a local daemon live under `.cocoindex_code/` in the project and under the user's settings directory; nothing in this plugin uploads them.

Embeddings are computed where the user's ccc settings say. With the default local model (the `[full]` install and `sentence-transformers`), no code leaves the machine. When `~/.cocoindex_code/global_settings.yml` names a cloud embedding model through LiteLLM, for example an OpenAI, Gemini or Voyage model with its API key, `ccc` sends the text of code chunks to that provider to embed them. That choice is made in ccc's own settings, not by this plugin, and the skill's settings reference documents it.

This plugin holds no hooks, servers or scripts, only the skill. The same repository also offers a Claude Code plugin with an MCP server and hooks that re-index on session start and after edits, installed from the repository's own marketplace; the CocoIndex Code README covers both. Use one or the other, not both.

## License

Apache-2.0, the same as CocoIndex Code. The skill text here is the one shipped in the repository, except that its installation notes describe the install in prose instead of showing package-manager commands.
