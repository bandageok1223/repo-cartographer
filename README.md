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

下面三行全部是本机实测（`scripts/bench.py`，假设 12 轮会话）。**本仓库这一行的数字随每次改动刷新**，
换机器/换版本会变；后两行是外部仓库，这台机器上已经没有它们的 checkout，因此**未能复测**，按历史实测保留。

| 仓库 | 朴素做法（全量塞） | 结构化做法 | 差距 |
|---|---|---|---|
| 本仓库 30 文件 | 10,422,360 tok | 1,399 tok | 7,450× |
| zod 591 文件 | 103,000,000 tok | 1,262 tok | 81,969× |
| openai SDK 1,379 文件 | 209,000,000 tok | 2,244 tok | 93,178× |

两个数字值得停一下。

**第一，塌方是 O(R²) 而不是线性的。** 一次全局 map 是一次性花费，但它**变成了对话历史的一部分**。之后的每一轮，这份历史都会跟着重发一遍。于是总成本不是 `一次 map 的成本`，而是 `单轮成本 × R(R+1)/2`。仓库越大、对话越长，这笔钱越接近平方。

**第二，比倍数更硬的是：单轮就超窗口。**

| 仓库 | 单轮全量 | 200K 窗口装得下？ |
|---|---|---|
| 30 文件（本仓库） | 133,620 tok | ✅ |
| 591 文件 | 1,326,210 tok | ❌ |
| 1,379 文件 | 2,680,658 tok | ❌ |

591 文件的仓库，单轮就要 133 万 token。主流模型 200K 的上下文窗口在**第一步就爆了**——这时候讨论"省 99% 还是 99.5%"没有意义，因为它从来不是一个能用的策略。

小仓库里看不出来，是因为 14 万 token 塞得下，重发十几轮也扛得住。这个差别不是「大一点」，是**性质不同**——阈值就在中间某处，而且一旦越过去了，靠调提示词调不回来。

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

每个命令的上限是 `BUDGETS[budget]` 字节，而且**约束的是整个回包，不只是 `body`**。**超了就返回被裁过的内容并标记 `truncated: true`，同时给出继续拉的参数**——不许静默截断（假装返回了全部），也不许超发（"这次内容多，破个例"）。破例一次，预算这个概念就破产了，因为调用方从此无法根据预算做规划。

「整个回包」是踩出来的：早期 `_fit()` 只把 `body` 压进预算，元数据（`budget`/`next_paths`/`files`…）和 MCP 外壳全在预算之外。
实测 `symbols --budget deep` 的 body 是 11,719 B（限 12,000，看着合规），线上实发却到 25 KB 量级。
现在 `body` 只拿剩余额度（各命令按实测膨胀率预留 500–520 B），`tests/test_budget_overrun.py` 盯着这条不许退回去。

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

三个字段里有两个必须先看清口径：

- **`tokens_this_reply` 是估算**，不是分词器实测。`est_tokens()` 按 latin ≈ 4 B/token 算，
  对代码偏乐观（真实值更接近 2–3 B/token），所以这个数字宜按"下限"读。
- **`saving_pct` 对 `deps` / `dump` 是 `null`**——它们的对位基线不是"整文件/整仓库"，
  拿那个当分母算出的 99% 没有区分度。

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
map           bytes_raw=449844（整个仓库）  reply=163B  saving=99.96%   ← 无信息量
deps          bytes_raw=42581（整个文件）   reply=444B  saving=null     ← 已置 null，不再编数
search        bytes_raw=276646             reply=680B  saving=99.75%   ← 无信息量
read --anchor bytes_raw=78680（整个文件）   reply=850B  saving=98.92%   ← 有意义
```

`deps` 的 `saving_pct` 现在是 `null`：它从来没打算把文件内容带回来，对位基线是
`grep -n 'import\|from' FILE`，拿整文件当分母算出来的 99% 是恒等式、没有区分度。`dump` 同理。

**任何"摘要 vs 全文"的比值都接近 100%。** 想比较哪个命令真的更值，看绝对值：

```
map 41 tok · symbols 163 · search 170 · deps 111 · read --anchor 240
```

（本仓库，`scripts/_e2e_check.py` 走真实 MCP stdio 协议实测的输出 token；
`map`/`symbols`/`deps` 是 `tiny`，`read` 是 `normal --around 15`。`saving_pct` 对 `deps`/`dump` 已经置 `null` 了——
它们压根不是"从全文里省出来的"，给个 99% 只是数字自我美化。）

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
          40 _mk_store                 # 表头带语言/行数/符号数；files[] 只有 [{"path": ...}]
deep    同 normal 的表头；files[] 给完整字段 {path, lang, lines, symbol_count}
```

```json
{
  "status": "ok",
  "query": "repo_cartographer/*.py",
  "files": [{"path": "repo_cartographer/__init__.py"}],
  "matched_files": 9,
  "files_returned": 3,
  "budget": "normal",
  "budget_bytes": 4000,
  "truncated": true,
  "cost": {"bytes_raw": 78680, "bytes_this_reply": 660, "tokens_this_reply": 165, "saving_pct": 99.16},
  "body": "## repo_cartographer/__init__.py [py] lines=35 symbols=1\n  21 __getattr__\n...",
  "next_range": null,
  "remaining": 6,
  "next_cursor": "缩窄 glob 或换下一批文件",
  "next_paths": ["repo_cartographer/cmd.py", "repo_cartographer/graph.py"]
}
```

（下面贴的是 `normal` 档；同一个 glob 换 `deep` 档时 `files[0]` 变成
`{"path": …, "lang": "py", "lines": 35, "symbol_count": 1}`，`bytes_this_reply` 2,706 / `tokens_this_reply` 677。）

四个要点，`files[]` 的形态和旧版 README 记的不一样：

- **`files[]` 里从来没有 `symbols` 数组**（`symbol_count` 或什么都不给）。符号名已经在 `body` 里
  （`行号 名字` 一行一个），再序列化一遍就是双写——deep 档光这一项曾占 10,964 B。
- **`tiny` 档不带 `files[]`**：小预算要的是"在哪个文件"，`body` 已经给了。
- **`normal` 档的 `files[]` 只有 `path`**：`truncated`/`remaining` 给了却没清单属于信息不一致（违反铁律 5），
  所以补一个最简清单，但不带 `lang`/`lines`/`symbol_count`。
- **`tiny` 档的续拉提示是 `next` 一句话**，不是 `next_paths` 路径数组（后者在 tiny 档比正文还占地方）。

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

两种锚点都支持：符号名（`anchor_match: "exact"`）和**行号**（`anchor_match: "line"`，
即 `--anchor 41`）。行号锚点是按 `next_range` 续拉所必需的——`next_range[0]` 就是个行号。

遇到**单行比预算还宽**（minified JS、base64 内嵌资源、超长字符串）时，`next_range` 会是 `null`
并附带 `wide_line` 说明（行号 / 字节数 / 替代方案）。这时二段拉救不了你，只能换 `deep` 或换读法——
给个永远前进不了的 `next_range` 比直接说"做不到"更糟。

### `search` — 索引内检索

```bash
repo-cartographer --root ./my-project search "createServer" --budget tiny
```

路径、符号名、行内容三路匹配。输出**自动选形态**：

- 纯文本装得下 → `mode: "plain"`，直接回 `path:line:内容`（对齐 grep，最省）
- 装不下 → `mode: "structured"`，`results` 数组承载数据，`body` 只留摘要

**`tiny` 档强制 `plain`**：`structured` 的 `results` 每条约 100 B，1200 B 里装不下有意义的内容，
而 tiny 的语义本来就是"给个方向"。同一个 query 换个预算档就会换形态——`BUDGETS` 在本仓库三档实测：

| 档位 | mode | 回包 |
|---|---|---|
| `tiny` | plain | 680 B / 301 tok |
| `normal` | structured | 282 B（body）/ 806 tok（整条响应） |
| `deep` | plain | 3,139 B / 1,124 tok |

形态不是"选"出来的，是正文放不放得下的直接结果。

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

**给了实现，就不再重复给命中。** 搜 `_fit` 时旧版 `body` 有 10 条命中 934 B，其中 `README.md:695`
提到 `_fit`、测试里的 `test_*_fit` 全在稀释——而 `impl` 已经精确定位到 `cmd.py:66`。
现在 `body` 只留定义那一行 + 一句计数：

```
repo_cartographer/cmd.py:66:_fit
（另有 10 处引用，已省略——凡开 include_impl 就只看定义，要看全部别开这个参数）
```

省略了多少条由 **`hits_omitted`** 字段显式给出（`_fit` 是 10，`budget_bytes` 是 19）。
不静默丢信息——这是铁律 5 在这条路径上的落点。

实测效果：`_fit` 的 `body` 从 934 B 降到 144 B，整条回包 **252 → 178 tok**。

> **自证字段的修正**：`cost.tokens_this_reply` 原先只量 `body`，`impl` 那 296 B 没算进去——
> 搜 `_fit` 时报 44 tok，真实约 178。**自证字段低报比不报更坏**，现在量的是整个回包（含 `impl`）。

拒绝给 `impl` 时有两种语义，**必须分清**：

- **额度够、但这段确实不该给** → `impl: null` + `impl_skipped` 说明原因：
  `multi_file`（多文件都有同名定义）/ `no_symbol_match`（query 只是子串）。
- **空间真的不够** → `impl` 和 `impl_skipped` **两个字段整个不出现**。
  因为 `impl:null` + `impl_skipped` 这 46 B 在 tiny 档会把本来就贴着 1200 B 的回包顶穿。
  调用方拿到的语义是"这个预算档放不下实现"，隐含含义就是去用更大预算或 `read --anchor`。

**实测**（真实 MCP 协议，整条响应 token）：

| 查询 | 两次往返（`search` + `read --anchor`） | 一次往返（`--include-impl`） | 节省 |
|---|---|---|---|
| `_fit` | 366 + 567 = **933** | **234** | **75%** |
| `budget_bytes` | 575 + 601 = **1,176** | **293** | **75%** |

上表省的不是 `impl.body` 的大小，而是**整个第二次回包**。
注意 `budget_bytes` 那一行的"一次往返"只有 293 tok 里的大部分是协议外壳——
因为 `hits_omitted` 收掉了 19 条引用，`body` 只剩一行定义。

> 这些数是**代码一改就会漂**的：同一个 `_fit` 查询本轮先后量到 189 → 252 → 178。
> 表里比的是"一次往返 vs 两次往返"，不是某个固定 token 数。

注意预算档：`budget_bytes` 这类查询在 `tiny` 下会**整个没有 `impl` 键**（见上）——
回包连同元数据已经贴着 1200 B，装不下实现。要一次拿到实现从 `normal` 起步。
这是"预算约束整个回包"的直接后果：`impl` 不是白送的，它得从同一个 cap 里挤。

`impl` 的窗口按**符号边界**截断，不是固定行数：短函数不会连带后面几个函数。

### `dump` — 全量图落盘

```bash
repo-cartographer --root ./my-project dump                      # 默认 <root>/.repo-cartographer-map.json
repo-cartographer --root ./my-project dump --out codebase.map.tsv
```

**这是唯一输出全量的命令，而它不把内容送进上下文，只写文件。** 需要全图时，dump 出来再用 grep/awk 在文件上查——那条链路里没有 `tokens_this_reply`，因为一切发生在你的 shell 里。

不给 `--out` 时产物落在 **`<root>/.repo-cartographer-map.json`**，即"被索引的那个项目"里，
不是进程当前目录。索引描述的是 `root`，产物就该跟着 `root`。

```json
{
  "out": "/path/to/my-project/.repo-cartographer-map.json",
  "files": 29,
  "symbols": 603,
  "json_bytes": 44194,
  "truncated": false,
  "cost": {
    "bytes_raw": 450088,
    "bytes_this_reply": 207,
    "tokens_this_reply": 56,
    "saving_pct": null,
    "saving_pct_note": "unset: dump 只写盘不返内容，saving 是恒等式"
  }
}
```

**`tokens_this_reply` 不是 0，`saving_pct` 是 `null`。** 这条回包自己也占 207 B / 56 tok（只有一句统计和路径），
而它的 `saving_pct` 被显式置 `null` 并附一句 `saving_pct_note`——因为 dump 的 `bytes_raw` 是整仓库、
`body` 是一条确认，`1 - 207/450088` 是个恒等式，没有信息量。

dump 的意义在于 `json_bytes`（这里 44 KB）留在了磁盘上、**没有进上下文**：
全量图换成一条两百来字节的确认。要 0 成本就得别调它。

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
  "cost": {"bytes_raw": 42581, "bytes_this_reply": 444, "tokens_this_reply": 111,
           "saving_pct": null,
           "saving_pct_note": "unset: 对位基线是 grep -n import（967B），deps 回包 1009B，不省反亏"}
}
```

`resolved: null` 与 `near_paths` 一样，是铁律 5 的产物：外部包、动态拼接路径、解析不到的库内路径都老实承认。

**注意 `saving_pct` 是 `null` 而不是 99%。** 早先它报 99.44%（分母是整个文件），
但对位基线不是「整读文件」——你要看 import 会用 `grep -n "import\|from" file`，那只有 967B，
而 deps 的完整回包是 1,009B，**实际比 grep 还贵 42B**。本仓库实测也一样：
`rg -n "^\s*(import|from)" repo_cartographer/mcp_server.py` 是 429 B / 107 tok，
`deps` 回包 444 B / 111 tok。

deps 的价值在**解析出的项目内依赖**（`resolved` 那一列），不在省 token。给个会误导的百分比，
不如给 `null` 加一句实话。`dump` 同理——它的 saving 是恒等式。

#### `--reverse`：反查「谁 import 了我」

改代码前最该问的不是"我依赖了谁"，而是"**谁会因为我改动而崩**"。`--reverse` 直接回答后者。

```bash
repo-cartographer --root . deps repo_cartographer/store.py --reverse              # 直接依赖者
repo-cartographer --root . deps repo_cartographer/tokens.py --reverse --depth 2  # 再往上追一层
```

MCP 对应 `cartographer_deps` 的 `reverse: true` / `depth: 1`（`depth` 上限 5）。

本仓库实测（`normal` 档）：

```json
{
  "status": "ok",
  "path": "repo_cartographer/store.py",
  "reverse": true,
  "depth": 1,
  "count": 8,
  "truncated": false,
  "budget": "normal",
  "cost": {"bytes_raw": 464114, "bytes_this_reply": 479, "tokens_this_reply": 122,
           "saving_pct": null,
           "saving_pct_note": "unset: 对位基线是 grep -rn 反查，不是整读仓库；reverse 的价值在解析出的依赖"},
  "body": "# deps --reverse repo_cartographer/store.py  depth=1  count=8\n## 第 1 层（8 个）\n  repo_cartographer/__init__.py  <- .store\n  repo_cartographer/cli.py  <- .store\n...",
  "dependents": [
    {"path": "repo_cartographer/__init__.py", "imports": ".store", "depends_on": "repo_cartographer/store.py"},
    {"path": "repo_cartographer/cli.py", "imports": ".store", "depends_on": "repo_cartographer/store.py"}
  ],
  "layers": [8]
}
```

三条必须知道的语义：

- **没人 import 它时是 `count: 0` + `status: "ok"`，不是 `not_found`。**
  "文件存在但没人依赖"和"文件不存在"是两件完全不同的事，混成一个状态会让调用方误判。
  实测 `deps repo_cartographer/__main__.py --reverse` → `status: ok, count: 0`。
- **文件真不存在才是 `not_found`**，并给 `near_paths` 候选（铁律 5）。
- **`saving_pct` 同样是 `null`**：对位基线是 `grep -rn` 反查，不是"整读仓库"；`--reverse` 的价值在
  **解析出的依赖图**（跨文件、相对路径、别名都算好了），不在省 token。

分层实测（`tokens.py`）：`depth=1` 有 **4** 个直接依赖者，`depth=2` 涨到 **19** 个，
第 2 层一下多出 15 个——所以"我只改了一个底层模块"这句话，在 depth=2 上通常才是真的。

`dependents[]` 与 `layers[]` 只在 `normal` / `deep` 档给；`tiny` 档只有 `body`
（正文里已经是分层的 `路径 <- import 串` 清单，结构化副本是同一份数据的第二遍）。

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
| 重构前摸影响面 | `deps --reverse --depth 2` | 正向查"我依赖谁"，反向查"谁会被我炸" |

---

## 基准

全部由 `scripts/bench.py` 在本机实测，可复现。**R 是假设的会话轮数，不是实测**——真实对话轮数因人而异，所以下面给了多档。

### 三种策略的复杂度差别

这是整件事的核心，也是一张表说不清的地方：

| 策略 | 单轮开销 | 跨 R 轮 | R=12 时的形态 |
|---|---|---|---|
| `cartographer` | 常数（~1.3K tok） | **O(R)** | 只回摘要和切片，规模无关 |
| `naive`（grep + 定点读） | 随仓库线性涨 | **O(R)** | 便宜，但要靠多轮试错 |
| `naive-full`（全量 map 进上下文） | 等于整个仓库 | **O(R²)** | 第 k 轮历史里躺着 k−1 份仓库快照 |

`cartographer` 的绝对开销在**千级 tok**，与仓库规模无显著相关（三个规模实测 1,399 / 1,262 / 2,244）。这才是它值得存在的理由——不是"省了多少百分比"，是**开销与仓库规模解耦**。

> 严格说它不是"完全不变"：仓库大了，`map` 里的目录行和热点文件名会多一些，所以 1,399 → 1,262 → 2,244 有轻微波动。但这是常数级的波动，而 `naive` 是线性的、`naive-full` 是二次的。
> 本仓库那一档是**每次改代码就会变**的数字：加一个文件、改一个函数都会动它。所以它的量级可比，绝对值不必当真。

### 测量：三个规模 × 四档轮数

> **口径声明**：本节所有 `tok` 数值由 `est_tokens` 换算，**是估算不是精确计数**
> （见铁律 4 的精度说明）。相对比较的误差约 ±30%，取决于目标分词器。
> **但方向和数量级是可靠的**——133 万 vs 2,244 是三个数量级的差距，
> 换任何分词器都推翻不了。`bytes` 那一列是实测的。

本仓库（30 文件，单轮全量 133,620 tok，**装得下**）：

| R | `naive-full` 累计 | `naive` 累计 | `cartographer` | 倍数 |
|---|---|---|---|---|
| 3 | 80.2 万 | 19.9 万 | 1,399 | 573× |
| 6 | 280.6 万 | 39.8 万 | 1,399 | 2,006× |
| 12 | 1,042.2 万 | 79.5 万 | 1,399 | 7,450× |
| 30 | 6,213.3 万 | 198.8 万 | 1,399 | 44,413× |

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
| 30 文件（本仓库） | 133,620 tok | ✅ | — |
| 591 文件 | 1,326,210 tok | ❌ | 6.6× |
| 1,379 文件 | 2,680,658 tok | ❌ | 13.4× |

中仓库单轮就要 133 万 token，是 200K 窗口的 6.6 倍。主流模型**第一步就爆了**。这时候讨论"省 99% 还是 99.5%"没有意义——`naive-full` 从来就不是一个能用的策略，所谓"省"是在跟一个不存在的基线比。

小仓库看不出来，是因为 14 万 token 塞得下，重发十几轮也扛得住。**阈值在中间某处，越过去就回不来了。**

### 单工具粒度（本仓库，E2E 实测）

| 命令 | saving_pct | bytes_raw | bytes_this_reply | tokens_this_reply |
|---|---|---|---|---|
| `map`（tiny） | 99.96% | 458,205 B | 163 B | 41 |
| `symbols`（tiny） | 99.16% | 78,680 B | 660 B | 165 |
| `read --anchor`（normal，around=15） | 98.92% | 78,680 B | 850 B | 240 |
| `search`（tiny） | 99.76% | 285,007 B | 680 B | 170 |
| `deps`（tiny） | `null` | 43,695 B | 444 B | 111 |

这些数字来自 `scripts/_e2e_check.py`，走的是真实 MCP stdio 协议，不是直接调函数。
注意 `bytes_raw` 是"这条命令的对位基线"，不是同一个数——`symbols`/`read` 是命中/单文件的字节，
`search`/`map` 是整个仓库的字节。**不同命令的 `saving_pct` 不能横向比**，要比绝对值那两列。

### 复现

```bash
# 单仓库
python scripts/bench.py --root <目标仓库> --rounds 3,6,12,30

# 多规模扫描，一次出全套表
python scripts/bench.py --scale-sweep --roots <A> <B> <C> --rounds 3,6,12,30
```

**建索引是一次性成本**：591 文件 750ms / 1,379 文件 1,382ms（历史实测）。之后增量更新，无变化时全跳过。

本机当前实测（本仓库 30 文件）：首次 `index` 45 ms，索引文件 1,753,088 B（1.67 MB）；
再跑一次 `files=30 / indexed=1 / skipped=29 / elapsed_ms=42`——只有改过的那一个文件重抽符号。
索引大小是符号 + FTS 的固定开销，与源码字节数同阶。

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
- **25 种语言（34 个后缀）之外的东西当普通文件处理。** 有扩展名但没覆盖的语言，索引会记文件、不抽符号。
- **大仓库的 `index` 内存占用与文件数线性相关。** 默认 `max_files=20000` 上限，超了会截断扫描范围——这是保护，但也意味着超大 monorepo 需要分目录分别索引。

---

## 什么时候不该用它

上面那些百分比是单工具粒度的数字，**换个口径会得到不同结论**。这里给出真实会话中的等价对照——同样拿到信息，各花多少 token：

| 任务 | 基线（`rg`） | 用它 | 结论 |
|---|---|---|---|
| 已知符号名 + 要那段实现 | 338（`rg -A40`；45 那条不可达，见下） | **178** | 省 47% ✅ |
| 模糊关键词 → **拿到实现**（完整任务） | 455 | **112** | 省 75% ✅ |
| 改代码前查影响面（`deps --reverse`） | 4,553 | **122** | **省 97%** ✅ |
| 首次摸底（`map`） | 164 | **41** | 省 75% ✅ |
| 只想要行号，不打算看实现（`symbols`） | 2,917 | **165** | **省 94%** ✅ |
| 拿单个函数实现（`read --anchor`，`_fit`） | 163 | 129 | 省 21% ✅ |
| 拿单个函数实现（`read --anchor`，`budget_bytes`） | 163 | 187 | 亏 1.1 倍 ⚠️ |

**结论：6 类任务里 5 类省，只有"短函数 + 小结果集"这一类亏。** 口径（本仓库实测，
基线是 `rg` 的等价做法，"它"= `cost.tokens_this_reply`）：

- **已知符号名**：两种基线都写出来，但**其中一种不可达**，得说清楚：
  - `rg -n -A40 'def _fit' cmd.py` = 338 → 工具 **178**，**省 47%**（41 行里大半是后面几个函数）；
  - 「精确切到下一个 `def` 之前」= 45 tok —— 但这**不存在一条能一步到位的命令**：
    `rg -n 'def _fit'` 只给签名（14 tok，没有函数体）；
    `rg -A3` 是 44 tok 且**只在 2/31 个函数上够用**（本仓库 `cmd.py` 实测，
    最短 3 行最长 327 行，中位 18 行——猜行数猜错的概率是 94%）；
    `sed -n '66,68p'` 得先跑一次 `rg` 拿行号（两次往返），且行号随代码漂。
  - 所以 45 是**不可直接达成的下界**。真实选择集是：
    「两次往返 + 赌行数」或「338 tok 吃下 38 行噪音」或「178 tok 一次往返、范围按符号算」。
  **在这三者里 178 是最优的**——它买的不是"更少 token"，是"不用猜"。
  （178 本身也优化过一轮：原先给了 impl 还把 10 条命中全留在 body 里
  ——其中 `README.md` 提到 `_fit` 的行、测试里 name 含 fit 的用例全是噪音，
  占 934B。现在 impl 一旦给出，body 只留定义那一行 + 一句「另有 N 处引用」，
  252 → 178。省下来的不是靠少给信息，是靠不重复给。）
- **模糊关键词**：基线 = `rg -n -l 预算`（94）+ `rg -n -A40 'def budget_bytes'`（361）= 455；
  `search 预算 --include-impl` = 112。
- **查影响面**：基线 = `rg -n 'repo_cartographer\.store|\.store\b' -g '*.py' .` = **4,553**
  （它把 18 KB 里所有含 `.store` 的行全吐出来，其中大半是 `tests/` 里的导入）；
  `deps store.py --reverse` = 122（解析后的 8 个依赖者）。**差 37 倍。**
- **首次摸底**：基线 `rg --files -g '*.py'` = 164；`map --budget tiny` = 41。
- **只要行号**：基线 `rg -n '^\s*(def|class)\s' -g '*.py' repo_cartographer/` = 2,917；
  `symbols repo_cartographer/*.py --budget tiny` = 165。**省 94%**——这条以前被我判成赔本，是错的。
- **拿单个函数实现**：基线 `rg -n -A15 'def budget_bytes'` = 163。
  `read --anchor _fit --around 15` = **129**（省 21%）；`read --anchor budget_bytes --around 15` = **187**（亏 24 tok）。
  **亏的那 24 tok 是 MCP 协议固定开销**（外壳 + `cost` 三件套 + 控制字段），改实现消不掉。
  规律是：**你要的那段越短，协议开销占比越高**；`--around` 给得多一点反而摊薄了它。
  而 `budget_bytes` 之所以亏，是因为 `rg -A15` 撞上了文件边界只吐了 15 行——那是基线自己不够长的假象。

> ⚠️ 这些数字**随仓库内容漂**：同一个 `_fit` 查询，本轮先后量到 189 → 252 → 178
> （前两次是仓库变大，最后一次是实现改了"给 impl 就收掉冗余命中"）。**量级可信，尾数不可信**——
> 想复现请自己跑一遍 `audit-table.py`，不要照抄这里的绝对值。

> 这张表我重写过两次。第一次用的是**错的口径**：拿"整读文件"当分母（得出省 90%，等于自证式算命），
> 第二次拿"我自己习惯的 grep 姿势"当分母（得出三项亏损）。两次都不对。
> 现在这张的基线是 **`rg` 完成同一件事的真实输出**，逐条可复现（见 `scratch/archive/evidence/audit-table.py`）。
> 教训：**基线选错，结论会整个反过来**，所以这张表必须连着口径一起读。

### MCP 协议那层固定开销

**这是协议成本，不是实现浪费。** 实测（内层 = `content[0].text` 解析出的 JSON，
整条 = 实际发出去的 JSON-RPC 响应）：

| 工具 | 内层 text | 整条响应 | 包裹开销 |
|---|---|---|---|
| `map` | 80 tok | 106 tok | 26 tok |
| `symbols` | 246 tok | 291 tok | 45 tok |
| `read` | 245 tok | 355 tok | 110 tok |
| `search`（_fit + impl） | 149 tok | 234 tok | 85 tok |
| `deps --reverse` | 436 tok | 528 tok | 92 tok |

`{"jsonrpc":"2.0","id":N,"result":{"content":[{"type":"text","text":"<被再序列化一次的 JSON>"}]}}`
这层包装必须存在，固定吃 26–110 tok，与内容多少无关——`read` 和 `search` 的携带量大，
内层 JSON 被字符串化 + 转义一遍就多付了一倍字节。加上 `cost` 三件套与 `status`/`budget` 等
控制字段，**小结果集上固定开销约 60–110 tok，而 `rg` 裸跑是 0。**

这就是为什么上表里 `read --anchor` 会亏 24 tok：**小结果集追不平协议成本。**
但注意它只在"结果集非常小"时亏；一旦你要的东西超出一屏，`rg -A40` 的输出涨得比回包快得多。

### 所以正确的用法是分工

| 你的意图 | 用哪个 |
|---|---|
| 只记得一个词，**确定不打算看代码** | 直接 `rg -n` |
| 只记得一个词，**大概率要看实现** | **`search --include-impl`**（一次往返就拿到实现，省 75%） |
| 知道符号名，要**实现** | **`search --include-impl`（一次往返，最省）** |
| 知道文件路径，要某段 | `symbols` → `read --anchor` |
| 想知道改 A 会不会影响 B | `deps A --reverse --depth 2` |
| 第一次进陌生仓库 | `map`（≥50 文件收益明显） |

**判据只有一条：你到底要不要读那段代码。**

- 要读 → `search --include-impl`（实测省 75%）；只有"确定不看、只想知道在不在"才先用 `rg`。
- 实测里 `rg` 唯一稳赢的场景是 **`read --anchor` 这种"已经定位好、只要一小段"**——
  那时候 `rg -A15` 输出的就是你要的全部，而我们要额外付协议固定开销。

早期版本这条写的是"纯看命中，grep 更便宜"，那条建议过宽了：它把"我想找实现"这种
最常见的场景也推给了 `rg`，而实测在那种场景下 `search --include-impl` 省 75%。

诚实地说：一个能告诉你"我这里不划算"的工具，比一个宣称处处万能的工具更可信。

---

## Roadmap

按"先修最疼的"排，不按功能性感度排。

- [ ] **`watch`** — 常驻监视变更，免掉手动 `index`。索引不预热的痛苦目前排第一。
- [x] **符号边界切分** — ✅ 1.1.0 完成：`--include-impl` 与 `read --around` 的窗口都按符号边界截断，
      首尾空行剥掉但不越过定义行。剩下"预算切点对齐全库所有命令"仍在推进。
- [x] **`deps --reverse`** — ✅ 1.1.0 完成：`--reverse` / `--depth N`（上限 5），
      输出 `dependents[]` + `layers[]`，`count: 0` 与 `not_found` 严格区分。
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
