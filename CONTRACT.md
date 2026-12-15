# repo-cartographer — 项目契约（所有 subagent 必须遵守）

> 这是唯一事实来源。任何与你直觉冲突的地方，以此文件为准。

## 一句话

给 coding agent 用的代码库结构化回读层：**增量索引 + 硬预算切片 + 可自证省了多少 token**。
纯 Python 标准库，零运行时依赖。

## 为什么做（含真实数据）

见上游实测：小仓库省 96%，但**大仓库一次性全局 map 会 -247% 塌方**，因为历史每轮重发，成本 O(n²)。
全局的东西不能进上下文。这是本项目的立身之本。

## 五条铁律（违反即打回）

1. **禁止一次性全局 map 进上下文**。全量必须落盘（`dump`），主命令只回摘要。
2. **默认增量**。单次回复硬上限 `BUDGETS[budget]` 字节，超了必须二次拉，不许静默截断也不许超发。
3. **三档预算**：`tiny`=1200 / `normal`=4000 / `deep`=12000 字节。
4. **自证**。每次回复必须带 `bytes_raw` / `tokens_this_reply` / `saving_pct`。拒绝黑盒。
5. **失败显式**。找不到就回 `status: not_found` + `near_paths` / `available` 候选，不猜、不编。

## 技术约束

- **零第三方依赖**，只用 Python 标准库（`sqlite3`, `argparse`, `json`, `re`, `hashlib`, `pathlib`, `os`, `sys`）。
- **兼容 Python 3.10+**（不要用 3.12+ 专属语法如 `type` 语句）。
- Windows 路径必须正确（`os.sep` / `Path`，输出统一转 `/`）。
- 所有 stdout 强制 UTF-8（`stream.reconfigure`），否则 Windows 中文乱码。
- 所有命令支持 `--json`。
- 代码注释用中文，标识符用英文。

## 目录结构（目标态）

```
repo-cartographer/
├─ repo_cartographer/
│  ├─ __init__.py          # 版本号、公开 API
│  ├─ tokens.py            # est_tokens / head_bytes / 预算裁剪
│  ├─ scan.py              # walk / 语言识别 / 符号抽取
│  ├─ store.py             # SQLite schema + 增量索引（sha 跳过未变）
│  ├─ cmd.py               # map / symbols / read / search / dump / deps
│  ├─ cli.py               # argparse 入口
│  ├─ mcp_server.py        # stdio MCP server（JSON-RPC 2.0）
│  └─ graph.py             # import 依赖图
├─ tests/                  # 纯 stdlib unittest，必须全绿
├─ skills/repo-cartographer/SKILL.md
├─ scripts/bench.py        # 基准对比，出真实数字
├─ README.md
├─ pyproject.toml
└─ LICENSE                # MIT
```

## 各模块接口契约（照此实现，别乱改签名）

### `tokens.py`
```python
def est_tokens(s: str) -> int            # ~4B/token latin, ~1.05 tok/CJK char
def head_bytes(s: str, limit: int) -> tuple[str, bool]   # (裁剪后文本, 是否截断)
```

### `scan.py`
```python
SKIP_DIRS: set[str]
CODE_EXT: set[str]        # 带点，如 ".py"
DOC_EXT: set[str]
def lang_of(suffix: str) -> str          # 接受 ".py" 或 "py"，返回 "py"/"doc"/"other"
def extract_symbols(text: str, lang: str) -> list[dict]   # [{"name":str,"line":int}]
def walk(root: Path, max_files: int) -> list[Path]
```

支持语言：py ts tsx js jsx mjs cjs go rs java kt c h hpp cpp cc cs rb php swift dart lua gd sh ps1 sql vue svelte

### `store.py`
```python
class Store:
    def __init__(self, root: Path, db: Path)
    def build(self, max_files: int = 20000, force: bool = False) -> dict
        # 返回 {"files","symbols","bytes","indexed","skipped","elapsed_ms","db_bytes"}
        # 增量：按 sha 比对，未变文件跳过符号重抽；已删除文件从库中清除
    def stats(self) -> dict
```

### `cmd.py`（每个都返回 dict，且必须带 `cost` 字段）
```python
def cmd_map(store, budget, top) -> dict
def cmd_symbols(store, path_glob, budget) -> dict
def cmd_read(store, path, anchor=None, around=40, budget="normal") -> dict
def cmd_search(store, query, budget) -> dict
def cmd_dump(store, out) -> dict
def cmd_deps(store, path, budget) -> dict
```

### `graph.py`
```python
def extract_imports(text: str, lang: str) -> list[str]   # 原始 import 目标字符串
def resolve_imports(store, path) -> list[dict]           # [{"raw":str,"resolved":str|None}]
```

## 输出约定

成功读取类回复样例：
```json
{
  "path": "src/server.ts", "lang": "ts", "total_lines": 842,
  "range": [257, 274], "truncated": false,
  "cost": {"bytes_raw": 16218, "tokens_this_reply": 188, "saving_pct": 95.4},
  "body": "..."
}
```

失败：
```json
{"status": "not_found", "query": "...", "near_paths": ["..."]}
```

## 质量门槛（上线标准，一条都不能少）

- [ ] `python -m unittest discover tests -v` 全部通过
- [ ] 覆盖：tokens / scan / store 增量 / 五个命令 / 预算裁剪 / not_found / 中文与 CJK / Windows 路径
- [ ] `scripts/bench.py` 在真实仓库上跑出数字，写进 README
- [ ] 每个命令都验证过「不超预算」
- [ ] README 有可复制粘贴的 30 秒上手路径
- [ ] MIT LICENSE + pyproject.toml
