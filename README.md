# repo-cartographer

A local code index for AI coding agents. It answers "where is this defined" and "what reads this" without dumping files into the context window.

Pure Python standard library. No API keys, no vector database, no server. Every reply has a hard byte ceiling, and every reply reports what it cost.

```
$ repo-cartographer map --budget tiny
files=30 symbols=608 bytes=447300
langs: py:25, doc:5
repo_cartographer/ 9
tests/ 14
scripts/ 2
skills/ 1
CHANGELOG.md 1
README.md 1
CONTRACT.md 1
pyproject.toml 1
```

41 tokens to find out what a repo looks like. The same question answered by reading files costs about 152.

[Install](#install) • [Commands](#the-five-commands) • [Using it from an agent](#using-it-from-an-agent) • [When not to use it](#when-not-to-use-it)

---

## Why hard budgets

An agent that reads a whole codebase doesn't save tokens, it just fails later. The problem is that once a file is in the conversation, it stays there — every subsequent turn resends it. Cost grows quadratically with the number of turns, not linearly.

Measured on this repo with `scripts/bench.py`:

| Turns | Read everything | Read incrementally | cartographer |
|---|---|---|---|
| 3 | 738K | 190K | 1,399 |
| 12 | 9.60M | 761K | 1,399 |
| 30 | 57.2M | 1.90M | 1,399 |

The right column doesn't move. That is the whole point — not a percentage, but the fact that cost stops tracking repo size and turn count.

This repo is 30 files and its single-round full read is 123K tokens — it fits.
For a 591-file repo it's 1.33M, and a 200K context window fails on the first turn. At that size the question isn't "how much do we save" but "the naive approach never worked."

So: anything global goes to disk (`dump`), and anything that comes back to the conversation has a byte ceiling.

## The five commands

All five take `--budget tiny|normal|deep` = 1200 / 4000 / 12000 bytes, measured on the *entire reply*, not on the text body.

| Command | Question it answers |
|---|---|
| `map` | What's in this repo |
| `symbols GLOB` | Where is X defined |
| `read FILE --anchor X` | Show me X's implementation |
| `search Q --include-impl` | Find X and give me its implementation |
| `deps FILE [--reverse]` | What does this import / what imports this |

### `map`

See the example at the top. One line of stats, then one line per directory. No file tree — you asked for orientation, not an inventory. `--budget deep` adds hotspot files and per-language breakdown.

### `symbols`

```
$ repo-cartographer symbols "repo_cartographer/*.py" --budget tiny
## repo_cartographer/__init__.py
  21 __getattr__

## repo_cartographer/cli.py
  40 _mk_store
  46 _emit
  81 build_parser
  172 _cmd_index
  ...
## repo_cartographer/cmd.py
  41 budget_bytes
  49 cost_of
  66 _fit
```

Tiny mode is `path` + `line name` and nothing else. `--budget deep` adds `lang`, line counts, and per-file symbol counts. It never returns file contents.

### `read`

```
$ repo-cartographer read repo_cartographer/cmd.py --anchor budget_bytes
    41| def budget_bytes(budget: str) -> int:
    42|     """把预算名映射成字节数；未知名字按 normal 处理（宽进，但必须有界）。"""
    43|     if isinstance(budget, (int, float)):
    44|         return max(0, int(budget))
    45|     key = str(budget or "normal").strip().lower()
    46|     return BUDGETS.get(key, BUDGETS["normal"])
```

The window ends at the next symbol definition, not at a fixed line count. Short functions don't drag in the two functions below them.

`--anchor` also takes a line number, which matters when you're paginating: `next_range` in the reply is `[start, end]`, so `read FILE --anchor 740` reopens exactly there.

If a single line is wider than the whole budget — minified JS, a base64 blob — the reply sets `next_range: null` and adds a `wide_line` note. It won't hand you a pagination cursor that can never make progress.

### `search`

```
$ repo-cartographer search budget_bytes --include-impl --budget normal
repo_cartographer/cmd.py:41:budget_bytes
（另有 19 处引用，已省略——凡开 include_impl 就只看定义，要看全部别开这个参数）

impl: repo_cartographer/cmd.py [41, 46]  100 tokens
    41| def budget_bytes(budget: str) -> int:
    42|     """把预算名映射成字节数；未知名字按 normal 处理（宽进，但必须有界）。"""
    ...
```

`--include-impl` attaches the implementation when exactly one symbol in the repo has that exact name. Scattered call sites in twelve files don't matter — only the definition has to be unique.

When the impl is attached, the hit list collapses to the defining line plus a count (`hits_omitted`). You asked for the implementation; the other nineteen hits were noise.

### `deps`

```
$ repo-cartographer deps repo_cartographer/store.py
# deps repo_cartographer/store.py  total=9 resolved=2 external=7
__future__  -> (external)
hashlib  -> (external)
...
.scan  -> repo_cartographer/scan.py
.  -> repo_cartographer/__init__.py
```

```
$ repo-cartographer deps repo_cartographer/store.py --reverse
# deps --reverse repo_cartographer/store.py  depth=1  count=8
## 第 1 层（8 个）
  repo_cartographer/cli.py  <- .store
  repo_cartographer/mcp_server.py  <- repo_cartographer.store
  scripts/bench.py  <- repo_cartographer.store
  tests/fixtures.py  <- repo_cartographer.store
```

The forward direction answers "are my imports satisfied". The reverse direction answers "what breaks if I change this", which is the question you actually have after writing code. `--depth 2` walks one more level and returns `layers: [8, 15]` so you can tell direct callers from indirect ones.

Paths are resolved, not string-matched. `rg -n '\.store'` on this repo returns 18KB of every line that mentions it; `--reverse` returns the eight files that actually import it.

## The five rules

These are constraints, not features. Break one and the tool degrades into what it was meant to replace.

1. **Nothing global enters the conversation.** Whole-repo output goes to a file via `dump`. You grep the file.
2. **Hard byte ceiling per reply.** Not "usually fits". Exceed it and you get told to fetch again — never silent truncation, never overshoot.
3. **Three fixed budgets.** `tiny`=1200, `normal`=4000, `deep`=12000. Fixed so you can reason about cost without measuring.
4. **Every reply self-reports.** `bytes_raw`, `bytes_this_reply`, `tokens_this_reply`, `saving_pct`.
5. **Failure is explicit.** Not found means `status: "not_found"` plus `near_paths`. Nothing is guessed silently.

## Cost, and what it means

Every reply carries:

```json
"cost": {"bytes_raw": 208863, "bytes_this_reply": 886,
         "tokens_this_reply": 235, "saving_pct": 99.24}
```

`bytes_raw` and `bytes_this_reply` are measured. `tokens_this_reply` is estimated with `CJK×1.05 + rest/4` — **it is an estimate, and different tokenizers disagree by up to 2x**. On this repo, GPT-2's tokenizer reads 50% higher than the estimate, Qwen2.5's reads 1.4% lower. Treat it as an order of magnitude, not a bill.

`saving_pct` is `1 - bytes_this_reply / bytes_raw`. That ratio is honest but often uninformative: for `map` and `deps`, `bytes_raw` is the whole repo or the whole file, and any summary of a whole repo is going to look like 99%. **It answers "how much did I not read", not "is this better than the alternative".** For `deps` and `dump` it is `null`, because the real baseline is `grep -n import` and this tool does not beat it on bytes.

If you want a benchmark, use absolute numbers, not percentages.

## Install

```
pip install -e .
repo-cartographer --root . index
```

Python 3.10+. Zero dependencies.

## Using it from an agent

### MCP

```json
{
  "mcpServers": {
    "cartographer": {
      "command": "python",
      "args": ["-m", "repo_cartographer.mcp_server", "--root", "/path/to/repo"]
    }
  }
}
```

Five tools: `cartographer_map`, `cartographer_symbols`, `cartographer_read`, `cartographer_search`, `cartographer_deps`.

### Skill

`skills/repo-cartographer/SKILL.md` is a drop-in skill file for Claude Code and similar. It contains the decision table below plus worked examples.

### Which one to reach for

| You want | Use |
|---|---|
| To know what this repo is | `map` |
| A symbol's implementation, and you know its name | `search --include-impl` |
| A symbol's implementation, exact range, no guessing | `read --anchor` |
| What breaks if I change this file | `deps --reverse` |
| Just to see where a word appears | `rg -n` |

## Benchmarks

```
python scripts/bench.py --root . --rounds 12
python scripts/bench.py --scale-sweep --roots <A> <B> <C> --rounds 3,6,12,30
```

Numbers in this README come from those commands on this machine. **They move whenever the repo changes.** The 591-file and 1,379-file rows are historical — those checkouts are no longer on this machine and were not re-measured.

## When not to use it

This is the section that matters most, so here it is without hedging.

**Small repos.** Under a few hundred lines, `cat` and `ls` win. The index is overhead you don't need.

**You already know the path.** Just read the file. Don't call `map` first.

**You only want line numbers, not code.** Measured here: `rg -n 'def '` across the repo is 11,293 tokens. `symbols --budget tiny` is 165. Even restricted to one file it's 646 vs 165 — symbol extraction beats grep because grep returns every line that *mentions* `def`, including docstrings and strings. This one the tool wins; I'm listing it because it's the case people assume goes the other way.

**A very short function, when you're already positioned.** `rg -n -A15` on a 6-line function is 163 tokens; `read --anchor` on the same is 187. The 24-token gap is MCP protocol overhead — the envelope, the `cost` object, the control fields. It's not waste in the implementation, and it doesn't go away.

**You need to read a lot of code at once.** This tool moves bytes you don't need out of the way. If you genuinely need most of a file, reading it directly is cheaper than paginating through it in 1200-byte slices.

### What it does not do

No semantic search. No embeddings. No cross-file refactoring. No type inference. It parses imports and symbol definitions with regexes, and regexes get things wrong — a symbol inside a string literal, a decorator that changes the name, a dynamically constructed import path. When resolution fails you get `resolved: null`, not a guess.

## Similar tools

`rg` and `fd` solve the "find things fast" half of this. They're better at it and you should use them. What they don't do is report how much context they cost, or stop themselves from exceeding a budget — they can't, they're not in the conversation.

`ctags` and LSP servers give you accurate symbol data. They require the language toolchain to be present and configured; this needs neither, and works on a mixed-language repo in whatever state you find it.

The thing this does that the others don't: it lives on the agent's side of the wire.

## Roadmap

- [x] Symbol-boundary slicing
- [x] `--include-impl` (one round trip instead of two)
- [x] `deps --reverse`
- [ ] Pluggable tokenizer — use `tiktoken`/`tokenizers` when installed, fall back to the estimate
- [ ] `watch` — rebuild on file change
- [ ] Real-repo matrix in `scripts/bench.py`

## License

MIT.
