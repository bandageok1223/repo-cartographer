---
name: repo-cartographer
description: 陌生代码库的结构化回读工具——用增量索引 + 硬预算切片代替整库读取，省 90%+ 的 input token。当需要理解一个不熟悉的仓库、定位某个函数/类/接口在哪个文件哪一行、判断改某处会不会牵连别处、或者在 token 预算紧张时被要求「先摸清代码结构」时使用。触发词：陌生代码库、不熟悉的仓库、代码结构、这个函数在哪、符号定位、import 依赖、影响面、省 token、repo 太大读不完、codebase overview、find symbol。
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

1. **绝不一次性 map 整个仓库进上下文。** 全量清单只落盘（`cartographer_dump`），主命令只回摘要。大仓库全量 map 进历史，成本是 O(n²)，实测能倒亏 247%。
2. **先 `symbols` 定位，再 `read --anchor` 切片。** 直接整文件读，等于把索引白建了。
3. **预算默认 `tiny`。** 1200 字节不够再升 `normal`（4000），只有真要精读时用 `deep`（12000）。不要默认 `deep`。
4. **看 `cost` 字段。** 每次回复都带 `bytes_raw` / `tokens_this_reply` / `saving_pct`。如果某次 `saving_pct` 很低，说明你切错地方了，重新定位，不要硬读。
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
python -m repo_cartographer symbols --root . --glob "repo_cartographer/*.py" --budget tiny
```

输出形如 `repo_cartographer/cmd.py:128  def cmd_map(store, budget, top)` —— 行号就是下一步的 anchor。

### 3. 切片读（只读那一块）

MCP：
```json
{"name":"cartographer_read","arguments":{"path":"repo_cartographer/cmd.py","anchor":"cmd_map","around":15,"budget":"normal"}}
```
CLI：
```bash
python -m repo_cartographer read --root . --path repo_cartographer/cmd.py --anchor cmd_map --around 15 --budget normal
```

`around` 是上下各几行：只看签名用 `5`，要看实现用 `15`~`25`，`40` 是默认值（通常过大）。

### 4. 全文检索（只知道关键词）

MCP：
```json
{"name":"cartographer_search","arguments":{"query":"BUDGETS","budget":"tiny"}}
```
CLI：
```bash
python -m repo_cartographer search --root . --query BUDGETS --budget tiny
```

### 5. 影响面（改之前先看依赖）

MCP：
```json
{"name":"cartographer_deps","arguments":{"path":"repo_cartographer/cli.py","budget":"tiny"}}
```
CLI：
```bash
python -m repo_cartographer deps --root . --path repo_cartographer/cli.py --budget tiny
```

## 典型工作流：定位 → 切片 → 验证

```
① map --budget tiny              # 30 秒搞清楚这是个什么项目
② search "关键词"                 # 或者跳过 ①，直接在关键词上开刀
③ symbols --glob "src/**/*.py"   # 圈定文件范围，拿符号行号
④ read --anchor <符号名> --around 15 --budget normal
⑤ truncated == true → 再 read 一次，把 around 调大或换行号 anchor
⑥ deps --path <刚才那个文件>      # 确认改动不会牵连别人的调用约定
```

**第 ⑤ 步是最容易被忽略的一步。** `read` 返回体里 `truncated: true` 意味着你只拿到了一部分——根据 `range` / `total_lines` 判断还差哪一段，再定点补拉。不要假设你看到的就是全部。

## 什么时候**不要**用它

- **仓库很小**（十几个文件、总共几百行）：直接 `ls` + 读，索引反而是额外开销。
- **你明确知道文件路径**：直接读那个文件，不用 `map`，也不用 `search`。
- **你要改的文件刚刚自己写过**：内容在你上下文里，不必再读一遍。
- **要全量导出做离线分析**：用 `cartographer_dump` 落盘，然后对文件做 grep／脚本处理，不要把 `dump` 结果塞回上下文。
- **需要跑测试、执行命令**：这是 shell 的活，cartographer 只回源码结构。

### 已被实测验证的边界

在真实会话里跑出来的等价对照（同样拿到信息，各花多少 token）：

| 任务 | 不用它 | 用它 | 结论 |
|---|---|---|---|
| 已知符号名，要那段实现 | 4,732 | **470** | 省 90% ✅ |
| 改代码前查影响面 | 319 | **81** | 省 75% ✅ |
| 首次摸底，小仓库 25 文件 | 142 | **41** | 省 71% ✅ |
| 首次摸底，591 文件 | 886 | **339** | 省 62% ✅ |
| 只想要行号，不要实现 | **38** | 207 | **亏 5.5 倍** ⚠️ |
| 模糊关键词 → 拿到实现（完整任务） | 3,257 | **502** | 省 85% ✅ |

注意第五条：**只要行号的话，`grep` 38 token，我们 207。** 这个差距不是 bug，
是 MCP 协议的固定开销（外壳 28–48 + cost 23 + 字段若干）。所以这条要当成硬规则：

> **如果你只想知道"这个词出现在哪儿"、不打算看具体代码 —— 用 `grep -rn`，别调 `search`。**
> 只有当你接下来确实要读那段实现时，`search` 才划算。

## 工具分工（这条最重要，选错工具比不用更贵）

**MCP 协议本身有固定开销**：每次回复外层 JSON-RPC 包装吃 28–48 token，
加上 `cost`/`status` 字段约 25 token。**小结果集上这个固定成本追不平 `grep`。**

所以按这个分工走：

| 你的意图 | 用哪个 |
|---|---|
| 只记得一个词，不知道在哪 | **直接 `grep -rn`**，别调 `search` |
| 知道符号名，要**实现** | **`search --include-impl`（一次往返搞定，最省）** |
| 知道文件路径，要某段实现 | `symbols` → `read --anchor` |
| 想知道改 A 会不会影响 B | `deps` |
| 第一次进一个陌生仓库 | `map`（50 文件以上收益明显） |
| 要全量清单做离线分析 | `dump` 落盘，别读回上下文 |

一句话：**知道符号名 + 要看实现 → `search --include-impl`；纯粹想看一眼命中 → grep。**

### `--include-impl` 怎么用

```bash
cartographer_search {"query": "budget_bytes", "budget": "normal", "include_impl": true}
```

命中收敛时直接带回实现切片，省掉一次 `read` 往返。实测三个常用查询：
两次往返 3,400 tok → 一次 2,259 tok，**省 33.6%**。

触发判据是**符号精确定义唯一**——调用点散落在十几个文件不影响。返回里看：
- `impl` 有内容 → 直接用，不要再调 `read`
- `impl_skipped` 为 `multi_file` / `no_symbol_match` → 按普通搜索结果走，需要实现再 `read --anchor`
- `impl_skipped` 为 `budget` → 换 `deep` 预算，或直接 `read --anchor`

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
