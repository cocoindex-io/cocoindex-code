# CocoIndex Code for Claude

This plugin adds the **ccc** skill to Claude. The skill teaches Claude to search the current codebase by meaning with the `ccc` command: it finds the code that handles a concept or behavior without knowing its exact names, keeps the index up to date as files change, and reads the matched lines in context. Searches return file paths and line ranges over AST-based chunks, so Claude reads less of the repository to find the right place.

## What it runs

The skill runs the `ccc` command line tool, which must already be set up on this machine; the CocoIndex Code project page explains how to get it. Claude owns the index for a project: it runs `ccc init` when a project has no index yet, `ccc index` or `ccc search --refresh` when the index may be stale, and `ccc search` to look things up. The index and a local daemon live in a `.cocoindex_code` folder in the project and under the user's own ccc configuration; nothing in this plugin uploads them.

Embeddings are computed where the user's ccc configuration says. With the default local model (the full package and `sentence-transformers`), no code leaves the machine. When that configuration names a cloud embedding model through LiteLLM, for example an OpenAI, Gemini or Voyage model with the user's own key for it, `ccc` sends the text of code chunks to that provider to embed them. That choice is made in ccc's own configuration, not by this plugin, and the skill's reference on configuration documents it.

This plugin holds only the skill: no hooks, no servers, no scripts. The CocoIndex Code project also offers a fuller Claude Code plugin with an MCP server and hooks that re-index when a session begins and after edits. Use one or the other, not both.
