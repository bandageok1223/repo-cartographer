---
name: repo-cartographer
description: 陌生代码库的结构化回读工具——用增量索引 + 硬预算切片代替整库读取，把「一眼看完整个仓库」换成「每次只回刚好够用的那一段」。当需要理解一个不熟悉的仓库、定位某个函数/类/接口在哪个文件哪一行、判断改某处会不会牵连别处、或者在 token 预算紧张时被要求「先摸清代码结构」时使用。触发词：陌生代码库、不熟悉的仓库、代码结构、这个函数在哪、符号定位、import 依赖、影响面、省 token、repo 太大读不完、codebase overview、find symbol。
---

# repo-cartographer

给 AI agent 用的代码库「地图 + 切片器」。核心价值只有一个：**在不知道文件路径的情况下，用最少的 token 拿到刚好够用的那一段代码。**

## 什么时候用

满足其中任意一条，就用它：

- 面前是一个陌生仓库（或一个上千文件的项目），你不知道从哪开始读。
- 你要找一个**符号**（函数 / 类 / 方法 / 接口 / struct）定义在哪个文件的哪一行。
- 你要知道「谁 import 了我」或「我 import 了谁」，评估改动的爆炸半径。
- 上下文快满了，但你还得继续啃这个库。
- 用户在某个具体文件名都没提的情况下问「这个项目是怎么跑的」「X 功能在哪实现的」。

## 铁律（违反就等于白装这个工具）

1. **绝不一次性 map 整个仓库进上下文。** 全量清单只落盘（`cartographer_dump`），主命令只回摘要。大仓库全量 map 进历史，成本是 O(R²)，越大越亏。
2. **先定位再切片，别整文件读。** 知道符号名 → `search --include-impl` 一次拿到实现；
   知道文件路径 → `symbols` 拿行号 → `read --anchor`。直接整文件读等于把索引白建了。
3. **预算默认 `tiny`。** 1200 字节不够再升 `normal`（4000），只有真要精读时用 `deep`（12000）。不要默认 `deep`。
4. **看 `cost` 字段。** 每次回复都带 `bytes_raw` / `bytes_this_reply` / `tokens_this_reply` / `saving_pct`。
   `saving_pct` 为 `null`（`deps` / `dump`）说明这条命令本来就不该用百分比衡量，看绝对值。
   `tokens_this_reply` 是估算（按 4 B/tok），代码上偏乐观，当"下限"读。
5. **`status: not_found` 不是错误，是提示。** 它会给你 `near_paths` / `available` 候选，照着候选改参数再来一次，不要自己脑补一个路径。

## 五个工具

MCP 工具名（以及一一对应的 CLI 命令）：

| MCP 工具 | CLI | 作用 |
|---|---|---|
| `cartographer_map` | `map` | 仓库摘要：语言分布、目录结构、热点文件、符号统计 |
| `cartographer_symbols` | `symbols` | 按路径 glob 列符号 + 行号 |
| `cartographer_read` | `read` | 单个文件切片读（支持 anchor 锚点） |
| `cartographer_search` | `search` | 全文检索，回行号摘要 |
| `cartographer_deps` | `deps` | import 依赖 → 仓库内解析路径 |

## 可以直接照抄的例子

### 1. 先摸底（不知道任何路径时）

MCP：
```json
{"name":"cartographer_map","arguments":{"budget":"tiny","top":5}}
```
CLI：
```bash
python -m repo_cartographer map --root . --budget tiny --top 5
```

拿到的是：语言占比、顶层目录、最大的 N 个文件、符号最多的 N 个文件。**到这里为止，不要再加深。**

### 2. 定位符号（拿到行号）

MCP：
```json
{"name":"cartographer_symbols","arguments":{"path_glob":"repo_cartographer/*.py","budget":"tiny"}}
```
CLI：
```bash
python -m repo_cartographer symbols --root . "repo_cartographer/*.py" --budget tiny
```

输出形如 `## repo_cartographer/cmd.py` 下面跟若干行 `  128 cmd_map` —— 行号就是下一步的 anchor。
（`tiny` 档表头只留路径；`normal`/`deep` 会多 `[py] lines=1312 symbols=…` 后缀。）

### 3. 切片读（只读那一块）

MCP：
```json
{"name":"cartographer_read","arguments":{"path":"repo_cartographer/cmd.py","anchor":"cmd_map","around":15,"budget":"normal"}}
```
CLI：
```bash
python -m repo_cartographer read --root . repo_cartographer/cmd.py --anchor cmd_map --around 15 --budget normal
```

`around` 是上下各几行：只看签名用 `5`，要看实现用 `15`~`25`，`40` 是默认值（通常过大）。

### 4. 全文检索（只知道关键词）

MCP：
```json
{"name":"cartographer_search","arguments":{"query":"BUDGETS","budget":"tiny"}}
```
CLI：
```bash
python -m repo_cartographer search --root . BUDGETS --budget tiny
```

输出有两种形态，**自动选**：装得下就是 `mode: "plain"`（一条条 `path:line:内容`，最省），
装不下才是 `mode: "structured"`（`results` 数组 + `body` 摘要）。同一个 query 换预算档就会换形态。

### 5. 影响面（改之前先看依赖）

MCP：
```json
{"name":"cartographer_deps","arguments":{"path":"repo_cartographer/cli.py","budget":"tiny"}}
```
CLI：
```bash
python -m repo_cartographer deps --root . repo_cartographer/cli.py --budget tiny
```

`deps` 的 `saving_pct` 是 `null`：它的对位基线是 `grep -n import`，不是整文件。
**它的价值在 `resolved` 那一列（项目内路径解析），不在省 token。**

### `deps --reverse`：改之前必查的方向

```bash
repo-cartographer --root . deps src/store.py --reverse --budget normal
repo-cartographer --root . deps src/store.py --reverse --depth 2 --budget deep
```

两个方向要分清，这是最容易搞错的地方：

| 你问的问题 | 用哪个 | 意思 |
|---|---|---|
| 改这个文件之前，它的依赖都就位吗 | `deps <文件>` | 它 import 了谁 |
| **改这个文件之后，谁会坏** | `deps <文件> --reverse` | **谁 import 了它** |

实测本仓库 `store.py --reverse`：8 个文件依赖它（`__init__.py` / `cli.py` /
`mcp_server.py` / `bench.py` / 三个测试）。光看正向的 `deps store.py`
只会告诉你它依赖 `tokens.py`，**完全看不到这 8 个调用方**。

`--depth 2` 会给出分层结果：

```json
{"count": 19, "layers": [4, 15]}
```

意思是 4 个直接依赖者 + 15 个两层外的。`layers` 有用是因为
「直接调用它的」要改签名，「间接的」通常不用——混在一起看会过度紧张。

**语义边界**：没有人 import 它时返回 `count: 0` + `status: "ok"`，
不是 `not_found`。文件存在但没人依赖是正常状态（叶子节点），
只有文件真不存在才 `not_found` + `near_paths`。

**MCP 对应参数**：`cartographer_deps` 的 `reverse: true` / `depth: 1`（上限 5）：

```json
{"name":"cartographer_deps","arguments":{"path":"repo_cartographer/store.py","reverse":true,"depth":2,"budget":"tiny"}}
```

**改底层模块请用 `--depth 2`**：实测 `tokens.py` 在 `depth=1` 只有 4 个直接依赖者，
`depth=2` 涨到 19 个——只改一层的账会漏掉 15 个。

`dependents[]` 与 `layers[]` 只在 `normal` / `deep` 档给；`tiny` 档只有 `body`
（正文里已经是分层的 `路径 <- import 串` 清单，结构化副本是同一份数据的第二遍）。

## 典型工作流：定位 → 切片 → 验证

```
① map --budget tiny              # 30 秒搞清楚这是个什么项目
② search "关键词" --include-impl  # 知道符号名就要实现：一次往返拿到切片
③ symbols "src/**/*.py"          # 知道文件范围：拿符号行号
④ read <文件> --anchor <符号名> --around 15 --budget normal
⑤ truncated == true → 再 read 一次，把 around 调大或换行号 anchor
⑥ deps <刚才那个文件> --reverse    # 确认改动会牵连谁（改完代码必做）
```

**第 ⑤ 步是最容易被忽略的一步。** `read` 返回体里 `truncated: true` 意味着你只拿到了一部分——根据 `range` / `total_lines` 判断还差哪一段，再定点补拉。不要假设你看到的就是全部。

**第 ⑥ 步要注意方向。** `deps <文件>` 答的是「**它** import 了谁」——改它之前想确认依赖是否满足。
但改完之后真正要问的是「**谁** import 了它」，那是 `--reverse`：

```bash
deps src/store.py --reverse              # 直接依赖者
deps src/store.py --reverse --depth 2    # 连间接依赖者一起，layers 分层给出
```

方向搞反的代价很实际：改了 `store.py` 只看它 import 了什么，会漏掉
`cli.py` / `mcp_server.py` / `bench.py` 这些**反过来依赖它**的调用方。

## 什么时候**不要**用它

- **仓库很小**（十几个文件、总共几百行）：直接 `ls` + 读，索引反而是额外开销。
- **你明确知道文件路径**：直接读那个文件，不用 `map`，也不用 `search`。
- **你要改的文件刚刚自己写过**：内容在你上下文里，不必再读一遍。
- **要全量导出做离线分析**：用 `cartographer_dump` 落盘，然后对文件做 grep／脚本处理，不要把 `dump` 结果塞回上下文。
- **需要跑测试、执行命令**：这是 shell 的活，cartographer 只回源码结构。

### 已被实测验证的边界

在真实会话里跑出来的等价对照（同样拿到信息，各花多少 token）：

| 任务 | 基线（等价 `rg`） | 用它 | 结论 |
|---|---|---|---|
| 已知符号名 + 要那段实现（一次往返） | 338 | **178** | 省 47% ✅ |
| 模糊关键词 → 拿到实现 | 455 | **112** | 省 75% ✅ |
| 改代码前查影响面（`--reverse`） | 4,553 | **122** | 省 97% ✅ |
| 首次摸底 | 164 | **41** | 省 75% ✅ |
| 只看某目录的符号行号 | 2,917 | **165** | 省 94% ✅ |
| 拿单个函数实现（`read --anchor`） | 163 | **187** | 亏 1.1 倍 ⚠️ |

（数字来自本仓库实测的 MCP 回包，按 `bytes/4` 换算；基线是真的跑 `rg` 量出来的输出字节数。
仓库一改这些数字就变，**看量级不看尾数**。）

### 「已知符号名」那格：45 tok 的基线是不可达的

有人会算「精确切到下一个 `def` 之前只要 45 tok，你们 178，亏 4 倍」。
这个算法**不存在一条能一步到位的命令**（本仓库 `cmd.py` 31 个顶层函数实测）：

| 想这么干 | 实际代价 |
|---|---|
| `rg -n 'def _fit'` | 14 tok，**只有签名，没有函数体** |
| `rg -A3` | 44 tok，但**只在 2/31 个函数上够用**（中位 18 行，最长 327 行） |
| `sed -n '66,68p'` | 得先跑一次 `rg` 拿行号（两次往返），行号还随代码漂 |
| `rg -A40` | 338 tok，白送 38 行无关代码 |

猜行数猜错的概率是 **94%**。而截断的实现比没有更危险——你以为拿到了全部，
照着改，实际漏了后半段逻辑。

所以真实选择集是：「两次往返 + 赌行数」/「338 tok 吃 38 行噪音」/「178 tok 一次往返、范围按符号算」。
**178 买的是"不用猜"，不是"更少 token"。**

### 亏损只看一种情况：短函数 + 小结果集

`read --anchor` 不是「一律亏」，而是**你要的那段越短，协议固定开销占比越高**：

| 目标 | `rg -A15` | 用它 | 结论 |
|---|---|---|---|
| `_fit`（3 行） | 163 | **129** | 省 21% ✅ |
| `budget_bytes`（6 行） | 163 | 187 | 亏 24 tok ⚠️ |

`budget_bytes` 亏是因为 `rg -A15` 撞上文件边界只吐了 15 行——基线自己不够长。
但差的 24 tok 确实是 MCP 协议硬成本（外壳 + `cost` 三件套 + 控制字段），**改实现消不掉**。

> `read` 的价值不在省 token：它按**符号边界**截断、支持 `anchor="740"` 行号定位、
> 单行超预算时明确返回 `next_range: null` 而不是给个拉不完的窗口。
> **追求最小 token 用 `rg`；追求"不多不少正好那段"、或需要可续拉窗口时用它。**

## 工具分工（这条最重要，选错工具比不用更贵）

**MCP 协议本身有固定开销**：每次回复外层 JSON-RPC 包装 + `cost`/`status`/`budget`
等控制字段，合计约 45–90 token。这个成本在**小结果集**上追不平 `rg`——
上表唯一亏损的 `read --anchor` 就是例子（差 24 token）。

但这个固定开销**只付一次**：省下的往返才是大头。
`search --include-impl` 相比「先 search 再 read」省掉一整次往返，
`deps --reverse` 相比反查十几个文件省掉的是几千 token。

所以按这个分工走：

| 你的意图 | 用哪个 |
|---|---|
| 只记得一个词，**确定不打算看代码** | `grep -rn` 先扫一眼 |
| 只记得一个词，**大概率要看实现** | **`search --include-impl`**（一次往返拿到实现，省 75%） |
| 知道符号名，要**实现** | **`search --include-impl`（一次往返搞定，最省）** |
| 知道文件路径，要某段实现（且要求不多不少） | `read --anchor` |
| **改文件之前/之后查影响面** | **`deps <文件> --reverse`** |
| 第一次进一个陌生仓库 | `map`（50 文件以上收益明显） |
| 要全量清单做离线分析 | `dump` 落盘，别读回上下文 |

一句话：**知道符号名 + 要看实现 → `search --include-impl`；
改代码 → `deps --reverse`；纯粹想看一眼命中 → grep。**

### `--include-impl` 怎么用

```bash
cartographer_search {"query": "budget_bytes", "budget": "normal", "include_impl": true}
```

命中收敛时直接带回实现切片，省掉一次 `read` 往返。实测三个常用查询：
两次往返 1,176 tok → 一次 293 tok，**省 75%**（本仓库 `budget_bytes`，真实 MCP 协议，整条响应口径）。
换 `_fit` 也一样：933 → 234，省 75%。

**开了它就别指望还给你全部命中。** 实现已经精确定位到某一行，`body` 只留定义行 +
一句计数，省略了多少条由 **`hits_omitted`** 显式给出（`_fit` = 10，`budget_bytes` = 19）。
想要完整命中列表，就别开这个参数——两者互斥是设计，不是 bug。

触发判据是**符号精确定义唯一**——调用点散落在十几个文件不影响。返回里看：
- `impl` 有内容 → 直接用，不要再调 `read`
- `impl_skipped` 为 `multi_file` / `no_symbol_match` → 按普通搜索结果走，需要实现再 `read --anchor`
- **`impl` 和 `impl_skipped` 两个键都不在** → 空间不够，实现被整个省略（连"拒绝"这 46 B 都放不下）
  → 换 `deep` 预算，或直接 `read --anchor`

`tiny` 档经常落到最后一种：整个回包（正文 + 元数据 + `impl`）共用同一个 cap，
实现挤不进去就得让位。**要一次拿到实现，从 `normal` 起步。**

## 读结果时先看这两个字段

- **`truncated: true`** —— 正文被预算切了。看 `range` / `next_range` / `next_cursor` 二段拉，
  别把"看到的"当成"全部的"。
- **`saving_pct: null`** —— `deps` 与 `dump` 现在给 `null` 并附 `saving_pct_note`。
  它们的对位基线不是"整文件/整仓库"，给个 99% 只会误导。**别拿它们比"谁更省"。**

## 装法

```bash
# CLI
python -m repo_cartographer map --root . --budget tiny

# MCP server（stdio）
python -m repo_cartographer.mcp_server --root . --db .repo-cartographer.db
```

MCP 客户端配置片段：
```json
{
  "mcpServers": {
    "repo-cartographer": {
      "command": "python",
      "args": ["-m", "repo_cartographer.mcp_server", "--root", "/path/to/repo"]
    }
  }
}
```

首启会建索引（一次性的），之后按 sha 增量，未改动的文件不重抽符号。新建索引的耗时／体积见 README 的基准表。
