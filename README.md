# repo-cartographer

A local code index for coding agents. It uses a small SQLite database to answer code-navigation questions through a CLI or a stdio MCP server: what is in this repository, where a symbol is defined, what surrounds it, where a term appears, and which files import what.

It requires Python 3.10 or newer and uses only the standard library. There are no API keys, embeddings, third-party packages, or external services.

## Install

```sh
git clone https://github.com/bandageok1223/repo-cartographer.git
cd repo-cartographer
python -m pip install -e .
```

Run these commands from any directory. Replace `/path/to/repo` with the project you want to index.

```sh
repo-cartographer --root /path/to/repo index
repo-cartographer --root /path/to/repo --budget tiny map
repo-cartographer --root /path/to/repo symbols "src/**/*.py"
repo-cartographer --root /path/to/repo read path/to/file.py --anchor function_name
repo-cartographer --root /path/to/repo search function_name --include-impl
repo-cartographer --root /path/to/repo deps path/to/file.py --reverse
```

The index is written to `<repo>/.repo-cartographer.db` by default. Pass `--db PATH` to put it elsewhere. CLI commands read the existing index; rerun `index` after changing files. Unchanged files are skipped after their SHA is checked.

## Commands

The five query commands accept `--budget tiny|normal|deep` and `--json`. The default budget is `normal`.

| Command | What it returns |
| --- | --- |
| `map` | A summary of files, symbols, languages, directories, and hotspots in larger repositories. |
| `symbols [GLOB]` | Function, class, method, and other symbol definitions with line numbers, optionally filtered by a path glob. |
| `read PATH [--anchor NAME\|LINE] [--around N]` | A window of the current file. Without an anchor it starts at line 1. An anchor starts two lines before the target; `--around` is the total number of lines and defaults to 40. |
| `search QUERY [--include-impl]` | Matching symbol names and file contents. With `--include-impl`, JSON and MCP responses also include the implementation when the query names a symbol with one uniquely resolved definition and the budget has room. |
| `deps PATH [--reverse] [--depth N]` | Forward: raw imports and best-effort resolution to repository paths. With `--reverse`: files that import `PATH`, up to `--depth` levels (default 1, maximum 5). |

In human-readable mode, the CLI prints the `body` to stdout and a one-line cost estimate to stderr. Use `--json` to see the complete response, including structured fields such as `impl`, `results`, `next_range`, and `dependents`.

Other CLI subcommands are `index`, `dump --out FILE`, `stats`, and `selftest`. `dump` writes the full index metadata (paths, counts, symbol names, and line numbers), not source text, and is not exposed through MCP.

## Budgets and cost reporting

`tiny`, `normal`, and `deep` set limits of 1,200, 4,000, and 12,000 bytes for the returned **body**. Structured fields, cost metadata, and the MCP response wrapper are outside that limit. Treat the budget as a limit on how much readable output the agent receives, not as a guarantee on the total wire size of a JSON or MCP response.

Responses normally include a `cost` object:

- `bytes_raw` is the comparison baseline, such as a file or the indexed source.
- `bytes_this_reply` is the byte count of the returned body as reported by the command.
- `tokens_this_reply` is an estimate using roughly `1.05` tokens per CJK character and one token per four other characters. It is not a tokenizer count and will differ from model billing.
- `saving_pct` compares `bytes_this_reply` with `bytes_raw`. It is `null` with a note for forward/reverse `deps` and `dump`, where that ratio is not a useful comparison.

Token counts and savings figures are approximate. Use `truncated`, `remaining`, `next_range`, and `remaining_lines` where present to request more data. Missing files or searches return a non-zero exit code and a `not_found` or `anchor_not_found` status in JSON.

## Use from an agent

MCP clients use a stdio server that exposes five tools: `cartographer_map`, `cartographer_symbols`, `cartographer_read`, `cartographer_search`, and `cartographer_deps`. Point `command` at the Python interpreter where the package is installed, and pass absolute paths.

```json
{
  "mcpServers": {
    "cartographer": {
      "command": "/absolute/path/to/python",
      "args": [
        "-m",
        "repo_cartographer.mcp_server",
        "--root",
        "/absolute/path/to/repo"
      ]
    }
  }
}
```

The MCP server builds or updates its index when it starts. It has no file watcher, so restart the server after code changes, or run the CLI `index` command. Client configuration keys can differ; confirm that `tools/list` returns the five tools above.

The repository also contains `skills/repo-cartographer/SKILL.md`, but it is not installed by `pip` and is not registered as an agent skill automatically. Its instructions currently lag behind the CLI and MCP defaults, so the MCP configuration above is the supported integration path.

## Limits

- This is not a replacement for semantic search, an LSP, a type checker, or a refactoring tool. Symbol and import extraction is regex-based and can miss decorated, generated, dynamic, or unusual definitions and imports. An unresolved import is reported as `resolved: null`; an `(external)` label does not prove the module comes from a third-party package.
- `deps --reverse` reports candidates from static imports, not runtime callers. Use it to locate code to inspect, not as proof of the impact of a change.
- `read --anchor` uses a fixed line window, not a symbol-body boundary. A numeric anchor begins two lines before the given line, so consecutive `next_range` windows can overlap.
- There is no file watcher. Incremental `index` avoids re-parsing unchanged files, but it still reads files to compute their hashes.
- Indexing skips common build and dependency directories, unsupported file types, files over 2 MB, and files beyond the default 20,000-file cap. See `repo_cartographer/scan.py` for the exact lists.
- Truncation is not uniform in every command. For example, `map` can stop listing directories when its body is full without a pagination cursor or a `truncated` flag. Check the returned directory list on large repositories.

Use direct file reads for small repositories or when you already know the path. `rg` is usually simpler for plain text search; this tool is useful when an agent needs a persistent index, concise structural answers, and bounded output across several queries.

## Development

```sh
python -m unittest discover -q
python -m repo_cartographer selftest
```

Both commands use temporary fixtures. Changes are tracked in [CHANGELOG.md](CHANGELOG.md). The project is released under the [MIT license](LICENSE).
