# repo-cartographer

**给 coding agent 用的代码库结构化回读层：增量索引 + 硬预算切片 + 可自证省了多少 token。** 纯 Python 标准库，零运行时依赖。

`pip install` 完就能用，不需要 API key、不需要向量库、不需要起服务。它把「代码库长什么样」变成一份可以反复查询的索引，并且**每次回应都硬性卡在预算内**，超了就让你二次拉，不静默截断，也不许超发。

[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](#30-秒上手)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Dependencies](https://img.shields.io/badge/dependencies-0-brightgreen.svg)](pyproject.toml)

---

## 为什么会有这个东西

先说那个反直觉的事实，因为整个项目就是为了绕开它。

**一次性把全量代码库 map 塞进上下文，在中大型仓库上根本不是"节省多少"的问题——它在第一步就已经装不下了。**

下面三行全部是本机实测（`scripts/bench.py`，假设 12 轮会话）：

| 仓库 | 朴素做法（全量塞） | 结构化做法 | 差距 |
|---|---|---|---|
| 本仓库 25 文件 | 6,970,000 tok | 1,904 tok | 3,660× |
| zod 591 文件 | 103,000,000 tok | 1,262 tok | 81,969× |
| openai SDK 1,379 文件 | 209,000,000 tok | 2,244 tok | 93,178× |

两个数字值得停一下。

**第一，塌方是 O(R²) 而不是线性的。** 一次全局 map 是一次性花费，但它**变成了对话历史的一部分**。之后的每一轮，这份历史都会跟着重发一遍。于是总成本不是 `一次 map 的成本`，而是 `单轮成本 × R(R+1)/2`。仓库越大、对话越长，这笔钱越接近平方。

**第二，比倍数更硬的是：单轮就超窗口。**

| 仓库 | 单轮全量 | 200K 窗口装得下？ |
|---|---|---|
| 25 文件 | 89,353 tok | ✅ |
| 591 文件 | 1,326,210 tok | ❌ |
| 1,379 文件 | 2,680,658 tok | ❌ |

591 文件的仓库，单轮就要 133 万 token。主流模型 200K 的上下文窗口在**第一步就爆了**——这时候讨论"省 99% 还是 99.5%"没有意义，因为它从来不是一个能用的策略。

小仓库里看不出来，是因为 89K token 塞得下，重发十几轮也扛得住。这个差别不是「大一点」，是**性质不同**——阈值就在中间某处，而且一旦越过去了，靠调提示词调不回来。

于是有了这个项目的两条基本设计压力：

1. **全局信息不能进上下文，只能落盘。** 要全图就用 `dump` 写到文件里，让 agent 去 grep 那个文件，而不是把图贴进对话。
2. **单次回应必须有硬上限。** 不给上限的「按需返回」在实践中总会退化成「返回全部，反正不多」。

第三条压力是事后才意识到的：**如果省了多少不能自证，那这个工具和「感觉省了」的提示词没区别。** 所以每条回复都带 `cost`。

---

## 五条铁律

下面五条是项目的**约束**，不是功能清单。实现上违反任意一条，这个工具就退化成它本想替代的东西。

### 1. 禁止一次性全局 map 进上下文

全量必须落盘（`dump` 写文件），主命令只回摘要。`map` 输出的是「目录结构 + 文件数 + 热点 + 符号计数」，不是文件内容集合。需要看具体内容就用 `read` 定点拉。

这条是上面那张表格的直接推论。它意味着这个工具在「让我一眼看完整个仓库」这个需求上**故意**不给满足——如果你要的是那个，直接用 `find` + `cat` 拼一份，别用这个。

### 2. 默认增量，单次回复有硬字节上限

每个命令的上限是 `BUDGETS[budget]` 字节。**超了就返回被裁过的内容并标记 `truncated: true`，同时给出继续拉的参数**——不许静默截断（假装返回了全部），也不许超发（"这次内容多，破个例"）。破例一次，预算这个概念就破产了，因为调用方从此无法根据预算做规划。

硬上限是整个设计里最不舒服的部分，也是唯一能让成本可预测的部分。

### 3. 三档预算，档位固定

| 档位 | 上限 | 适用场景 |
|---|---|---|
| `tiny` | 1200 字节 | 只要「那个函数在哪、签名长什么样」 |
| `normal` | 4000 字节 | 默认档。要看实现但不需要全文 |
| `deep` | 12000 字节 | 需要整段读一个文件、或者全文比对时 |

档位固定而不是任意数值，是为了让调用方可以按档位做成本估算，也为了让 agent 在没有上下文时有一个安全的默认值。

### 4. 自证

每次回应必须带 `bytes_raw` / `tokens_this_reply` / `saving_pct` 三个字段。**拒绝黑盒。** 没有这三个数字，"省了 token" 就只是一句话。你可以拿 `bytes_raw` 乘一下自己核对——这就是为什么它是字节数而不是 token 数。

**这三个字段的精度不同，必须分开看：**

- `bytes_raw` / `bytes_this_reply` / `saving_pct` — **实测，可复算**。纯 UTF-8 字节比，不经过任何估算。
- `tokens_this_reply` — **估算**，用 `CJK×1.05 + 其余/4` 换算。**不同分词器下真值相差可达 2 倍**：实测本仓库 27 个文件，GPT-2（cl100k）口径比估算**高 50%**，Qwen2.5 口径只**低 1.4%**。所以这个数字适合看量级和相对比较，不适合当精确账单。

之所以不改成精确计数：仓库要零依赖，内置一个 tokenizer 违背这个前提。真实校准脚本在 `scratch/archive/evidence/calibrate-tokens.py`（离线、只读）。

**但 `saving_pct` 的口径必须看清**，否则它会被读成一件它并不是的事：

| 命令 | `bytes_raw` 是什么 | `saving_pct` 有意义吗 |
|---|---|---|
| `read` | 整个文件 | **有**——它本来可以整读，现在只切一段 |
| `symbols` | 命中文件的字节和 | 有（相对"读这些文件"） |
| `search` / `deps` / `map` | 整个文件 / 整个仓库 | **没有**——这些命令天然就是摘要，99% 是定义决定的，不是成就 |

实测（本仓库）：

```
map           bytes_raw=410817（整个仓库）  reply=174B  saving=100.0%   ← 无信息量
deps          bytes_raw=52412（整个文件）   reply=322B  saving=99.4%    ← 无信息量
search        bytes_raw=268924             reply=271B  saving=99.9%    ← 无信息量
read --anchor bytes_raw=52412（整个文件）   reply=2065B saving=96.1%    ← 有意义
```

**任何"摘要 vs 全文"的比值都接近 100%。** 想比较哪个命令真的更值，看绝对值：

```
map 43 tok · search 67 · deps 80 · read --anchor 516 · symbols 676
```

这条区分不是为了自我贬低，是因为一个 99% 的数字如果被当成"这个命令省了 99%"，
用户会在该用绝对值的场合（比较工具）用错指标。

### 5. 失败显式

找不到就回 `status: not_found` 加上 `near_paths` / `available` 候选。**不猜、不编。**

这是条看起来最不重要、实际最容易违反的约束。一个"差不多就是这个文件"的猜测，在 agent 流水线里会变成一次基于错误前提的编辑。返回候选列表让调用方自己决定，比返回一个高置信度的错误答案便宜得多。

---

## 30 秒上手

零配置。`--root` 指到你的项目，先建索引，然后查。

```bash
pip install git+https://github.com/bandageok1223/repo-cartographer.git

repo-cartographer --root ./my-project index
repo-cartographer --root ./my-project --budget tiny map
repo-cartographer --root ./my-project read src/server.ts --anchor handleRequest
```

三行各自在干什么：

- `index` 扫一遍仓库，把「文件 → 语言 → 符号 → sha」写进 `./my-project/.repo-cartographer.db`。第一次会慢，之后只处理变了的文件。输出是一份统计，不是文件列表。
- `map` 在 `tiny` 预算（1200 字节）下回一张目录级摘要。注意它回的东西**读起来**就只是一张小表，不会给你贴代码。
- `read --anchor` 只要 `handleRequest` 那一段，实测 16,218 字节的文件回 188 token。

三行跑完你就理解了全部设计：**索引是离线的，回应是有上限的，每次都说省了多少。**

Windows PowerShell 同样适用，不加任何引号或转义：

```powershell
repo-cartographer --root .\my-project index
repo-cartographer --root .\my-project --budget tiny map
```

---

## 命令参考

所有命令都支持 `--json`（给 agent 用）和人类可读输出（给人用）。下面贴的都是 `--json` 的片段。

### `index` — 建立/更新索引

```bash
repo-cartographer --root ./my-project index
```

增量按 sha 比对：未变的文件跳过符号重抽，新增的加入，删除的从库里清掉。

```json
{
  "files": 412,
  "symbols": 3187,
  "bytes": 2893401,
  "indexed": 37,
  "skipped": 375,
  "elapsed_ms": 214,
  "db_bytes": 1146880
}
```

`indexed + skipped == files`——这是自证：第二次跑同样的索引，`indexed` 应该只有你改过的那几个文件。

### `map` — 目录级摘要

```bash
repo-cartographer --root ./my-project --budget tiny map
```

只回结构，不回内容。这是铁律 1 的落点。

```json
{
  "budget": "tiny",
  "limit": 1200,
  "dirs": [
    {"path": "src", "files": 128, "symbols": 1420},
    {"path": "tests", "files": 96, "symbols": 880}
  ],
  "hot": ["src/server.ts", "src/store.ts", "src/router.ts"],
  "cost": {"bytes_raw": 48112, "tokens_this_reply": 291, "saving_pct": 99.4}
}
```

### `symbols` — 符号表

```bash
repo-cartographer --root ./my-project symbols "src/**/*.ts" --budget normal
```

要「那个东西定义在哪」时用这个，不要 `read` 整个文件。

输出形态按预算档切换——表头格式和 `files[]` 都存在（本仓库实测）：

```text
tiny    ## repo_cartographer/cli.py
          40 _mk_store                 # 表头只留路径；不带 files[]；续拉提示是 next 一句
normal  ## repo_cartographer/cli.py [py] lines=393 symbols=15
          40 _mk_store                 # 表头带语言/行数/符号数；带 files[]（只有 symbol_count）
deep    同 normal 的表头；files[] 里同样只有 symbol_count，没有 symbols 数组
```

```json
{
  "status": "ok",
  "query": "repo_cartographer/*.py",
  "files": [
    {"path": "repo_cartographer/cli.py", "lang": "py", "lines": 393, "symbol_count": 15}
  ],
  "matched_files": 9,
  "files_returned": 3,
  "budget": "normal",
  "budget_bytes": 4000,
  "truncated": true,
  "cost": {"bytes_raw": 169085, "bytes_this_reply": 2200, "tokens_this_reply": 550, "saving_pct": 98.7},
  "body": "## repo_cartographer/__init__.py [py] lines=35 symbols=1\n  21 __getattr__\n...",
  "next_range": null,
  "remaining": 6,
  "next_cursor": "缩窄 glob 或换下一批文件",
  "next_paths": ["repo_cartographer/cmd.py", "repo_cartographer/graph.py"]
}
```

三个要点，`files[]` 的形态和旧版 README 记的不一样：

- **`files[]` 里没有 `symbols` 数组**，只有 `symbol_count`。符号名已经在 `body` 里（`行号 名字` 一行一个），
  再序列化一遍就是双写。
- **`tiny` 档不带 `files[]`**：小预算要的是"在哪个文件"，`body` 已经给了。
- **`tiny` 档的续拉提示是 `next` 一句话**，不是 `next_cursor` + `next_paths` 路径数组（后者在 tiny 档比正文还占地方）。

### `read` — 定点读

```bash
repo-cartographer --root ./my-project read src/server.ts --anchor handleRequest
repo-cartographer --root ./my-project read src/server.ts --around 40
```

```json
{
  "status": "ok",
  "path": "src/server.ts",
  "lang": "ts",
  "total_lines": 842,
  "range": [257, 274],
  "anchor": "handleRequest",
  "anchor_match": "exact",
  "truncated": false,
  "cost": {"bytes_raw": 16218, "tokens_this_reply": 188, "saving_pct": 95.4},
  "body": "..."
}
```

`range` 是实际给出的行区间。`truncated: true` 表示预算把它切了——看 `range` 判断完整性，不要假设拿到了完整函数。
锚点没精确命中时 `anchor_match` 会退化成 `text`，那一刻的 `range` 起点**不是**符号定义行。

### `search` — 索引内检索

```bash
repo-cartographer --root ./my-project search "createServer" --budget tiny
```

路径、符号名、行内容三路匹配。输出**自动选形态**：

- 纯文本装得下 → `mode: "plain"`，直接回 `path:line:内容`（对齐 grep，最省）
- 装不下 → `mode: "structured"`，`results` 数组承载数据，`body` 只留摘要

同一个 query 换个预算档就会换形态——`BUDGETS` 在本仓库三档实测：tiny/plain 680 B、
normal/structured 281 B、deep/plain 2,612 B。形态选错了不是 bug，是正文放不放得下的直接结果。

```json
{
  "status": "ok",
  "mode": "plain",
  "cost": {"bytes_raw": 49144, "tokens_this_reply": 60, "saving_pct": 99.52},
  "body": "src/server.ts:812:export function createServer("
}
```

#### `--include-impl`：一次往返拿到实现

知道符号名、又要看实现时，平时得两次调用（`search` 定位 + `read --anchor` 切片）。
加这个开关，命中收敛时直接把实现带回来，**省掉一次往返**。

触发判据是**符号精确定义唯一**——不是“命中只落在一个文件”。调用点散落在十几个文件无所谓，
只要全文只有一处 `def budget_bytes`，答案就是唯一的。

```json
{
  "impl": {
    "path": "repo_cartographer/cmd.py",
    "symbol": "budget_bytes",
    "range": [41, 46],
    "body": "    41| def budget_bytes(budget: str) -> int:\n    42|     \"\"\"...\"\"\"\n...",
    "tokens": 100
  },
  "impl_skipped": null
}
```

`impl` 除了位置还带 `body`——所以它是"实现本身"，拿到就不用再调 `read`。
切片首尾的空行会被剥掉，但不会越过符号定义行（`[39,48]` 九行里四行是空行，现在收成 `[41,46]` 六行）。

不带时 `impl: null`，`impl_skipped` 说明原因：
`multi_file`（多文件都有同名定义）/ `no_symbol_match`（query 只是子串）/ `budget`（放不下）。

**实测**（真实 MCP 协议，本仓库 `budget_bytes`）：

| 路线 | tokens |
|---|---|
| `search` + `read --anchor`（两次往返） | 574 + 429 = **1,003** |
| `search --include-impl`（一次往返） | **574** |
| 节省 | **42.8%** |

上表省的不是 `impl.body` 的大小，而是**整个第二次回包**：`impl` 已经并进第一次的回包里，
增量只有约 120 tok，而一次独立的 `read --anchor` 要 429 tok。

注意预算档：`budget_bytes` 在 `tiny` 下 `impl_skipped: "budget"`（回包 313 tok 已经越过 1200 B），
要一次拿到实现用 `normal` 或 `deep`。

`impl` 的窗口按**符号边界**截断，不是固定行数：短函数不会连带后面几个函数。

### `dump` — 全量图落盘

```bash
repo-cartographer --root ./my-project dump --out codebase.map.tsv
```

**这是唯一输出全量的命令，而它不把内容送进上下文，只写文件。** 需要全图时，dump 出来再用 grep/awk 在文件上查——那条链路里没有 `tokens_this_reply`，因为一切发生在你的 shell 里。

```json
{
  "out": "codebase.map.tsv",
  "files": 27,
  "symbols": 564,
  "json_bytes": 41236,
  "cost": {"bytes_raw": 403908, "bytes_this_reply": 192, "tokens_this_reply": 53, "saving_pct": 99.95}
}
```

**`tokens_this_reply` 不是 0**——这条回包自己也占约 190 B / 50 tok（只有一句统计和路径）。
dump 的意义不在于这条回包是 0，而在于 `json_bytes`（这里 41 KB）留在了磁盘上、**没有进上下文**：
全量图换成"一条 185 字节的确认"。要 0 成本就得别调它。

### `deps` — import 依赖

```bash
repo-cartographer --root ./my-project deps src/server.ts --budget normal
```

解析不到的目标返回 `null`，不猜。

```json
{
  "status": "ok",
  "path": "src/server.ts",
  "imports": [
    {"raw": "./router", "resolved": "src/router.ts"},
    {"raw": "./store", "resolved": "src/store.ts"},
    {"raw": "express", "resolved": null}
  ],
  "count": 3,
  "resolved_count": 2,
  "cost": {"bytes_raw": 57098, "bytes_this_reply": 322, "tokens_this_reply": 81,
           "saving_pct": null,
           "saving_pct_note": "unset: 对位基线是 grep -n import（实测 967B），deps 回包 1009B"}
}
```

`resolved: null` 与 `near_paths` 一样，是铁律 5 的产物：外部包、动态拼接路径、解析不到的库内路径都老实承认。

**注意 `saving_pct` 是 `null` 而不是 99%。** 早先它报 99.44%（分母是整个文件），
但对位基线不是「整读文件」——你要看 import 会用 `grep -n "import\|from" file`，那只有 967B，
而 deps 的完整回包是 1,009B，**实际比 grep 还贵 42B**。

deps 的价值在**解析出的项目内依赖**（`resolved` 那一列），不在省 token。给个会误导的百分比，
不如给 `null` 加一句实话。`dump` 同理——它的 saving 是恒等式。

---

## 给 agent 用

### MCP

`mcp_server.py` 是一个 stdio JSON-RPC 2.0 server，把上面的命令暴露成 MCP 工具。配置片段：

```json
{
  "mcpServers": {
    "repo-cartographer": {
      "command": "python",
      "args": ["-m", "repo_cartographer.mcp_server", "--root", "."]
    }
  }
}
```

`--root` 用 `.` 是让 MCP server 跟着宿主的工作目录走；要固定某仓库就换成绝对路径。Windows 上如果 `python` 不在 PATH，把 `command` 换成 `py` 或解释器的绝对路径。

### Skill

`skills/repo-cartographer/SKILL.md` 是一份给 agent 看的操作说明：什么场景该调哪个命令、预算怎么选、`truncated` 之后怎么二段拉。

- **Claude Code**：把整个 `skills/repo-cartographer/` 目录拷到你的 skills 目录（个人级 `~/.claude/skills/`，项目级 `<repo>/.claude/skills/`）。
- **DSH / 其他支持 SKILL.md 的宿主**：同上，按宿主约定放进它的 skills 根目录，保持 `skills/repo-cartographer/SKILL.md` 这个相对层级。
- **不支持 skill 的宿主**：直接把 `SKILL.md` 的内容贴进系统提示。它本身是一段自足的指令文本。

### 给 agent 的建议预算

| 使用场景 | 建议 | 理由 |
|---|---|---|
| 先探索仓库有什么 | `map --budget tiny` | 1200 字节足够知道目录结构和热点 |
| 找某个定义在哪 | `symbols --budget tiny` → 命中后 `read --anchor` | 两步通常比一次 `read` 更省 |
| 要改某个函数 | `read --anchor NAME --budget normal` | 通常够，不够再 `--around` 放大 |
| 要看整个文件 | `read --budget deep` | 仍可能 `truncated`，看 `range` |
| 重构前摸影响面 | `deps` | `resolved: null` 的部分说明得靠 grep 兜底 |

---

## 基准

全部由 `scripts/bench.py` 在本机实测，可复现。**R 是假设的会话轮数，不是实测**——真实对话轮数因人而异，所以下面给了多档。

### 三种策略的复杂度差别

这是整件事的核心，也是一张表说不清的地方：

| 策略 | 单轮开销 | 跨 R 轮 | R=12 时的形态 |
|---|---|---|---|
| `cartographer` | 常数（~1.2–2.2K tok） | **O(R)** | 只回摘要和切片，规模无关 |
| `naive`（grep + 定点读） | 随仓库线性涨 | **O(R)** | 便宜，但要靠多轮试错 |
| `naive-full`（全量 map 进上下文） | 等于整个仓库 | **O(R²)** | 第 k 轮历史里躺着 k−1 份仓库快照 |

`cartographer` 的绝对开销落在 **1,200–2,300 tokens 区间内，与仓库规模无显著相关**（三个规模实测 1,904 / 1,262 / 2,244）。这才是它值得存在的理由——不是"省了多少百分比"，是**开销与仓库规模解耦**。

> 严格说它不是"完全不变"：仓库大了，`map` 里的目录行和顶部文件名会多一些，所以 1,904 → 1,262 → 2,244 有轻微波动。但这是常数级的波动，而 `naive` 是线性的、`naive-full` 是二次的。

### 测量：三个规模 × 四档轮数

> **口径声明**：本节所有 `tok` 数值由 `est_tokens` 换算，**是估算不是精确计数**
> （见铁律 4 的精度说明）。相对比较的误差约 ±30%，取决于目标分词器。
> **但方向和数量级是可靠的**——133 万 vs 2,244 是三个数量级的差距，
> 换任何分词器都推翻不了。`bytes` 那一列是实测的。

本仓库（25 文件，单轮全量 89,353 tok，**装得下**）：

| R | `naive-full` 累计 | `naive` 累计 | `cartographer` | 倍数 |
|---|---|---|---|---|
| 3 | 53.6 万 | 13.0 万 | 1,904 | 282× |
| 6 | 187.6 万 | 26.1 万 | 1,904 | 986× |
| 12 | 697.0 万 | 52.2 万 | 1,904 | 3,660× |
| 30 | 4,154.9 万 | 130.5 万 | 1,904 | 21,822× |

zod（591 文件，单轮全量 1,326,210 tok，**装不下**）：

| R | `naive-full` 累计 | `naive` 累计 | `cartographer` | 倍数 |
|---|---|---|---|---|
| 3 | 795.7 万 | 58.3 万 | 1,262 | 6,305× |
| 6 | 2,785.0 万 | 116.6 万 | 1,262 | 22,068× |
| 12 | 1.03 亿 | 233.2 万 | 1,262 | 81,969× |
| 30 | 6.17 亿 | 582.9 万 | 1,262 | 488,659× |

openai SDK（1,379 文件，单轮全量 2,680,658 tok，**装不下**）：

| R | `naive-full` 累计 | `naive` 累计 | `cartographer` | 倍数 |
|---|---|---|---|---|
| 3 | 1,608.4 万 | 131.2 万 | 2,244 | 7,168× |
| 6 | 5,629.4 万 | 262.3 万 | 2,244 | 25,086× |
| 12 | 2.09 亿 | 524.7 万 | 2,244 | 93,178× |
| 30 | 12.47 亿 | 1,311.6 万 | 2,244 | 555,484× |

**为什么这一列用「倍数」而不是「百分比」**：到 10⁸ 量级，所有百分比都挤在 100.000% 附近，四档轮数在表里看起来一模一样，没有信息量。倍数才能看出 R 从 3 到 30 涨了 78 倍。

### 真正的分水岭：它根本装不下

比"省多少"更硬的论点是**单轮全量就已经越过上下文窗口**：

| 仓库 | 单轮全量 | 200K 窗口装得下？ | 超窗倍数 |
|---|---|---|---|
| 25 文件 | 89,353 tok | ✅ | — |
| 591 文件 | 1,326,210 tok | ❌ | 6.6× |
| 1,379 文件 | 2,680,658 tok | ❌ | 13.4× |

中仓库单轮就要 133 万 token，是 200K 窗口的 6.6 倍。主流模型**第一步就爆了**。这时候讨论"省 99% 还是 99.5%"没有意义——`naive-full` 从来就不是一个能用的策略，所谓"省"是在跟一个不存在的基线比。

小仓库看不出来，是因为 89K token 塞得下，重发十几轮也扛得住。**阈值在中间某处，越过去就回不来了。**

### 单工具粒度（本仓库，E2E 实测）

| 命令 | saving_pct | 未裁剪时 | 实际回包 |
|---|---|---|---|
| `map` | 99.64% | 329,101 B | 299 tok |
| `symbols` | 98.29% | 33,774 B | 145 tok |
| `read --anchor` | 97.48% | 33,774 B | 240 tok |
| `search` | 99.32% | 174,782 B | 304 tok |
| `deps` | `null` | 57,098 B | 81 tok |

这些数字来自 `scripts/_e2e_check.py`，走的是真实 MCP stdio 协议，不是直接调函数。

### 复现

```bash
# 单仓库
python scripts/bench.py --root <目标仓库> --rounds 3,6,12,30

# 多规模扫描，一次出全套表
python scripts/bench.py --scale-sweep --roots <A> <B> <C> --rounds 3,6,12,30
```

**建索引是一次性成本**：25 文件 35ms / 591 文件 750ms / 1,379 文件 1,382ms。之后增量更新，无变化时全跳过（实测 8.8ms / 25 文件）。

### 已知局限

- 索引建到一半时首次调用会阻塞到索引完成——**这是有意的**（宁可等，不给半截结果），不是 bug。MCP 侧有 `--build-timeout` 可在超时后带部分索引先服务。
- 符号抽取是正则启发式，不是编译器级。它认识 `def`/`class`/`fn`/`export function` 这类声明，不认识宏生成的、动态拼出来的。

---

## 与同类的关系

先说结论：**在"精确理解代码语义"这件事上，下面几个都比我们强，而且强不少。** 我们的差异不在精度，在成本结构和调用方式。

| 项目 | 他们的定位 | 我们的差异 |
|---|---|---|
| **context-mode** | 上下文管理策略层，管整个对话的上下文体裁与压缩 | 我们是**取数层**：管"agent 从仓库里该拿多少字节回来"。两者可以叠：我们负责把回读做小，它负责把对话压紧。 |
| **xerj** | 结构化的代码检索/查询接口，偏查询能力 | 我们的重心在**预算硬上限与自证成本**，查询表达力不如它。要复杂查询用它，要可预测成本用我们。 |
| **serena** | 基于 LSP 的符号级编辑与检索，语义精度高 | **它比我们精确得多。** LSP 有真正的符号解析、跨文件跳转、类型信息。我们只有正则抽取，装饰器和多行签名会漏。代价是它需要语言服务器，我们只需要 Python。 |
| **ctags** | 符号索引的事实标准，语言覆盖极广 | 它只产索引，不管**回读**。我们的差异是带上预算与 `cost`——ctags 给你全部 tag，我们给你预算内的摘要。索引质量上 ctags 更成熟。 |
| **tree-sitter** | 增量解析器框架，精度接近编译器前端 | **它比我们精确，这是确定的。** 但它是个 C 库 + 语法包体系，依赖重。我们坚持零依赖，因此只能做正则级抽取，这是明确的取舍。 |
| **ast-grep** | AST 级结构化搜索与替换，能写模式匹配 | 它能做"找出所有符合这个语法形状的地方"，我们做不到。我们是"在预算内告诉你仓库大概长什么样"，它是精确的语法查询。 |

选型上的话：**如果你要精度，用 serena / tree-sitter / ast-grep；如果你要"agent 在不知道仓库长什么样的时候，花不超过 1200 字节知道个大概"，那是我们的位置。** 这两个需求不重叠，也不冲突。

顺便，`grep` 也不是我们的对手——我们是它前面的粗筛。跳过索引直接 grep 在大仓库上完全可行，只是每次都要全盘扫，而且结果不告诉你花了多少。

---

## 局限

写在这里而不是埋在第 12 页，因为下面每一条都会在实际使用中撞到。

- **不精确。** 符号抽取是正则启发式，不是 AST。装饰器链、多行签名、宏生成、字符串里的定义**会漏**。真要精确符号，用 serena 或 tree-sitter。
- **需要先建索引。** 没有索引的 `read`/`search` 要么报错要么退化。新建 clone 的仓库第一次 `index` 有一次性成本，万级文件量级下是数十秒到分钟级。索引不预热 = 每次冷启动。
- **不能替代 grep。** `search` 命中的是"这里可能有"，且只搜索引覆盖的文本。要精确文本匹配、正则、跨行匹配，仍然用 grep/ripgrep。
- **预算是按字节切的。** 切点可能落在一个函数中间。`truncated: true` 意味着你得结合 `range` 判断拿到的是不是完整逻辑单元。这是"硬上限"的直接代价。
- **动态 import 解析不出来。** `importlib`、`getattr`、模板拼接、别名映射都返回 `resolved: null`。这是老实承认，不是 bug。
- **26 种语言之外的东西当普通文件处理。** 有扩展名但没覆盖的语言，索引会记文件、不抽符号。
- **大仓库的 `index` 内存占用与文件数线性相关。** 默认 `max_files=20000` 上限，超了会截断扫描范围——这是保护，但也意味着超大 monorepo 需要分目录分别索引。

---

## 什么时候不该用它

上面那些百分比是单工具粒度的数字，**换个口径会得到不同结论**。这里给出真实会话中的等价对照——同样拿到信息，各花多少 token：

| 任务 | 不用它 | 用它 | 结果 |
|---|---|---|---|
| 已知符号名，要那段实现（`read --anchor`） | 4,732 | **470** | **省 90%** ✅ |
| 改代码前查影响面（`deps`） | 242 | **81** | 省 67% ✅ |
| 首次摸底，25 文件（`map`） | 142 | **41** | **省 71%** ✅ |
| 首次摸底，591 文件（`map`） | 886 | **339** | **省 62%** ✅ |
| 只想要行号，不打算看实现 | **38** | 207 | **亏 5.5 倍** ⚠️ |
| 模糊关键词 → **拿到实现**（完整任务） | 3,257 | **502** | **省 85%** ✅ |

### 为什么 `search` 单步赢不了 grep

**这是 MCP 协议的结构性成本，不是实现问题。** 实测：

| 工具 | 内层 text | MCP 外层 | 包裹开销 |
|---|---|---|---|
| `search` | 176 tok | 207 tok | 31 tok |
| `map` | 80 tok | 108 tok | 28 tok |
| `symbols` | 267 tok | 315 tok | 48 tok |

`{"content":[{"type":"text","text":"<再序列化一次的 JSON>"}]}` 这层包装必须存在，
固定吃 28–48 tok，与内容多少无关。加上 `cost` 约 23 tok（铁律 4 要求自证，不能删），
**小结果集上固定开销约 64 tok，而 `grep` 裸跑是 0。** 命中只有 6 条时数学上不可能赢。

### 所以正确的用法是分工

| 你的意图 | 用哪个 |
|---|---|
| 只记得一个词，不知道在哪 | **直接 `grep -rn`** |
| 知道大概位置，要找实现 | `symbols` → `read --anchor`（主力） |
| 想知道改 A 会不会影响 B | `deps` |
| 第一次进陌生仓库 | `map`（≥50 文件收益明显） |

**`search` 只在「搜完还要读实现」时用。** 纯看命中，grep 更便宜。

诚实地说：一个能告诉你"我这里不划算"的工具，比一个宣称处处万能的工具更可信。

---

## Roadmap

按"先修最疼的"排，不按功能性感度排。

- [ ] **`watch`** — 常驻监视变更，免掉手动 `index`。索引不预热的痛苦目前排第一。
- [ ] **符号边界切分** — 预算切点对齐到完整函数，而不是字节数。直接缓解"半个函数"问题。
- [ ] **`deps --reverse`** — 反查谁 import 了我，用于改动影响面评估。当前只能单向查。
- [ ] **`map --group-by dir`** — 按目录聚合，长仓库的 map 在 `tiny` 下仍然偏挤。
- [ ] **MCP `notifications/progress`** — 长索引过程上报进度，否则大仓库上调用方只能干等。
- [ ] **`bench.py --repos`** — 多仓库矩阵，输出可复现 JSON。README 的 `<待填>` 靠它。
- [ ] **可选 tree-sitter 后端** — 作为**可选**依赖提供精确模式，默认路径保持零依赖。前提是不破坏 `pip install` 即用。

暂不做：

- Vector / embedding 检索——引入第三方依赖，破坏零依赖前提；在"找东西在哪"上收益不抵成本。
- 增量语法解析——那是 tree-sitter 的领域，重做一遍不如直接可选接入。
- 代码修改 / 自动重构——那是编辑器的活，我们只回读。

---

## License

[MIT](LICENSE) © 2026 bandageok

用、改、商用、闭源分发都可以，保留版权声明即可。
