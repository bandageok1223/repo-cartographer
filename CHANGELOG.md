# Changelog

本文件格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

本项目只有一条硬性兼容承诺：**已经写进 README 的 JSON 字段名不改**。
命令行为可以优化，`cost` 的四个字段（`bytes_raw` / `bytes_this_reply` / `tokens_this_reply` / `saving_pct`）
不会消失——但 `saving_pct` 的值可以是 `null`（见 1.1.0）。

---

## [1.1.0] - 2026-12-16

性能与正确性版本。核心是**修掉一个阻断级 bug**：预算只约束 `body` 而不约束整个回包。

### Added

- `search --include-impl`：命中收敛时直接把实现切片带回来，省掉一次 `read` 往返。
  实测本仓库 `budget_bytes`：两次往返 1,025 tok → 一次 587 tok（**省 42.7%**，真实 MCP 报文）。
  触发判据是「**符号精确定义唯一**」——调用点散落多文件不影响，只要全文只有一处定义。
- `read --around` 的切片按**符号边界**截断：短函数不再连带后面几个函数。
- `tests/test_budget_overrun.py`（9 条）：按**整个序列化回包**计量预算，
  含「回包里不能有同一份数据出现两遍」的断言。
- `tests/test_output_mode.py`（5 条）：plain/structured 两种输出模式的契约。
- `tests/test_store.py::TestDeleteClearsAllTables`（3 条）：删除后 `files`/`symbols`/`fts` 三表清理。
- `tests/test_read_edge_cases.py`（7 条）：行号 anchor、`next_range` 往返、超宽行停住不死循环。
- `cost.bytes_this_reply`（新增字段）：本次实际发出的字节数。`bytes_raw` 是对位基线，
  `saving_pct` 由两者算出——三个字段都可核对。
- `cost.saving_pct_note`（新增字段）：`saving_pct` 为 `null` 时必须说明原因。
- `impl_skipped`（新增字段）：拒绝给 `impl` 的原因，`multi_file` / `no_symbol_match`。
  **空间不够时不走这条**——`tiny` 档会整个省略 `impl` 与 `impl_skipped` 两个键，
  因为 `impl:null` + `impl_skipped` 这 46B 会把本就贴着 1200B 的回包顶穿。
- **`deps --reverse`**：反查「谁 import 了我」，回答「改这个文件会炸哪些地方」。
  CLI 是 `deps <path> --reverse [--depth N]`（`depth` 默认 1，上限 5），
  MCP 是 `cartographer_deps` 的 `reverse: true` / `depth: 2`。
  输出 `dependents[]`（`path` / `imports` / `depends_on`）+ `layers[]`（每一层的个数）。
  正查 `deps X` 只会告诉你它依赖谁，**完全看不到调用方**——方向搞反就是漏掉全部影响面。
  实测本仓库 `store.py --reverse`：8 个依赖者；`tokens.py` depth=1 有 4 个、depth=2 涨到 19 个（`layers: [4, 15]`）。
  **语义边界**：没人 import 它是 `count: 0` + `status: "ok"`（叶子节点是正常状态），
  只有文件真不存在才 `not_found` + `near_paths`。`saving_pct` 同样是 `null`——
  对位基线是 `grep -rn` 反查，而 `--reverse` 的价值在解析出的依赖图，不在省字节。
  三档预算线上：tiny 479B / normal 479B / deep 479B（`tiny` 只给 `body`，不带结构化副本）。
- `tests/test_deps_reverse.py`：反向依赖的方向、`depth` 分层、`count: 0` vs `not_found` 的回归。

### Fixed

- **【阻断】预算只约束 body**：`bytes_this_reply` 只量 body，元数据与 MCP 外壳在预算外。
  15 个「命令×预算」组合里 5 个线上超发，最严重 `symbols@deep` 实发 25,324B（超 2.1 倍）。
  而自证字段反过来让人以为没超。现在按整个回包约束，全部 15 个组合合规。
- **`search` structured 模式双写**：`body` 与 `results` 把同一批命中写了两遍
  （实测 body 1,129B + results 1,713B）。现在 body 只回摘要，results 按档限条数。
- **`symbols` 的 `files[].symbols` 双写**：432 个符号名占 10,964B，与 body 完全重复。
  现在只留 `symbol_count`。
- **`read --anchor` 命中文档字符串**：符号抽取把模块 docstring 里的契约文本当定义，
  `read --anchor build` 返回注释而非实现。现在扫描时跳过 docstring 覆盖区间。
- **`search` 被单文件挤满预算**：测试文件的多个命中把实现挤出窗口。
  现在单文件命中上限 3 条，且实现排在测试之前。
- **`_window_slice` 硬裁后 `end_line` 不回写**：`range` 谎报的行数比 body 实际末行大。
- **`symbols` normal 档丢文件清单**：`truncated`/`remaining` 都给了却拿不到 `files[]`，
  信息不一致。现在 normal 档也带精简后的文件路径列表。
- **`read` 行号锚点不可用**：CLI/MCP 都写着"anchor 接受符号名或行号"，实现只认符号名，
  传 `3` 会走符号表查、返回 `anchor_not_found`。这在按 `next_range` 续拉时是致命的
  （`next_range[0]` 就是行号）。现在数字 anchor 按行号定位。
- **超宽行导致 `next_range` 死循环**：某行本身比预算宽（minified JS、base64 内嵌资源、
  超长字符串）时，每轮都从这行开始、每轮都装不下，后半截永远拿不到，而 `range` 看起来正常。
  现在检测到超宽行就 `next_range: null` 并给出 `wide_line` 说明（行号/字节数/替代方案）。
- **`dump` 默认输出跟着进程 cwd 走**：在别的目录调 `dump`，产物落到那个目录而不是被索引的项目里。
  现在 `out=None` 与相对路径都按 `store.root` 解析。
- **`saving_pct` 对 `deps` / `dump` 是数字自我美化**：`deps` 报 99.44%（分母 = 整个文件 57,098B），
  但看 import 的对位做法是 `grep -n import`（967B），而 `deps` 回包 1,009B——**实际比 grep 还贵 42B**。
  `dump` 更是恒等式。现在两者 `saving_pct` 置 `null` 并附 `saving_pct_note`。
- **`deps` tiny 档带 `imports` 数组**：与 `body` 是同一份数据（427B vs 333B），加 note 后会顶破 1200B。
  现在 tiny 档只回 `body`。

### Changed

- `search` 输出按预算自适应：装得下走 `plain`（对齐 grep 的 `path:line:内容`），
  装不下走 `structured`。`tiny` 档强制 plain——structured 的 results 在 1200B 里装不下有意义内容。
- `symbols` 精简：跳过空符号文件、`tiny` 档表头只留路径、去掉行号对齐填充（tiny 1,177B → 895B）。
  `files[]` 只留 `symbol_count`（符号名与 `body` 双写，deep 档光这一项就是 10,964B）。
- `map` 按仓库规模分档：`<50` 文件只回一行摘要 + 目录名，`≥50` 保留聚合表。
- `tokens_this_reply` 的精度在 README 明确声明：它是估算，
  不同分词器下真值可差 2 倍（GPT-2 口径高 50%，Qwen2.5 口径低 1.4%）。
  `bytes_*` 与 `saving_pct` 是实测字节比，不受此影响。
- 预算改为约束**整个回包**：各命令从 cap 里先预留 500–520B 给元数据与 MCP 外壳
  （`symbols` 用 `min(cap-500, cap*0.62)`，`read` 用 `cap-520`，`search` 的 plain 判定扣 520B）。
- 文档全面对齐实测：README / SKILL.md 的"省多少"表格改成**同一条信息的等价做法**作基线
  （`rg` 而不是"整读文件"），并如实标出亏的场景（`deps`、只要行号、单文件短符号）。
- CHANGELOG v1.0.0 的 `-247.5%` 一并撤下：那是同一套不可靠基线的产物，改成 O(R²) 的可证表达。

### Deprecated

- `saving_pct` 对 `map` / `deps` / `search` 不再作为性能指标解读：
  这些命令的 `bytes_raw` 是整文件或整仓库，而回复天然是摘要，
  99% 由定义决定。比较命令优劣请看绝对 token 数。

- `search` 结果里的 `hits` 字段（v1.0.0 时期的形状）：已被 `mode` + `body` + `results` 取代。

---

## [Unreleased]

### 计划中

- `watch` 命令：常驻监视文件变更，免去手动 `index`。
- `deps --reverse`：反查「谁 import 了我」，用于改动影响面评估。
- MCP 协议层支持 `notifications/progress`，长索引过程可上报进度。
- `scripts/bench.py` 增加真实开源仓库矩阵（`--repos`），输出可复现的 JSON。
- 可插拔 tokenizer：检测到 `tiktoken`/`tokenizers` 就用真实计数，否则回落估算。
- README 基准表里 zod / openai SDK 两行是历史实测，本机已无那两个 checkout，
  **未能复测**——把 `bench.py --repos` 做出来后重新量一遍。

---

## [1.0.0] - 2026-12-15

首个可安装版本。目标不是功能多，而是**约束立得住**：宁可少回信息，也不许把上下文打爆。

### 新增

- **索引层（`store.py`）**
  - SQLite 单文件索引，默认落在 `<root>/.repo-cartographer.db`。
  - 增量：按文件内容 sha 比对，未变文件跳过符号重抽；已删除文件自动从库中清除。
  - `build()` 返回可审计的统计：`files` / `symbols` / `bytes` / `indexed` / `skipped` / `elapsed_ms` / `db_bytes`。

- **扫描层（`scan.py`）**
  - 目录遍历带 `SKIP_DIRS`，绕开 `node_modules` / `.git` / `dist` / `__pycache__` 等。
  - 语言识别覆盖 26 种后缀：`py ts tsx js jsx mjs cjs go rs java kt c h hpp cpp cc cs rb php swift dart lua gd sh ps1 sql vue svelte`。
  - 正则符号抽取（函数 / 类 / 方法 / 顶层常量），只取名字与行号，不建 AST。

- **预算层（`tokens.py`）**
  - `est_tokens()`：latin 约 4 字节/token，CJK 约 1.05 token/字符。
  - `head_bytes()`：按字节裁剪并显式告知是否截断。
  - 三档硬预算：`tiny`=1200 / `normal`=4000 / `deep`=12000 字节。

- **命令层（`cmd.py`）**
  - `map`：目录摘要 + 热点文件，不吐全文。
  - `symbols`：按 glob 过滤符号表。
  - `read`：单文件读取，支持 `--anchor` 锚定到某个符号附近（`--around` 控制行数）。
  - `search`：索引内文本/路径/符号检索。
  - `dump`：全量图落盘到文件，**不进上下文**。
  - `deps`：基于 `graph.py` 的 import 依赖关系。
  - 所有命令均返回带 `cost` 字段的 dict，且支持 `--json`。

- **依赖图（`graph.py`）**
  - `extract_imports()` 按语言提取原始 import 目标。
  - `resolve_imports()` 尽力解析为库内路径，解析不到返回 `null` 而不是猜一个路径。

- **CLI（`cli.py`）**
  - `repo-cartographer --root PATH <command>`，argparse 实现，零配置可用。
  - stdout 强制 UTF-8（`stream.reconfigure`），Windows 控制台中文不乱码。

- **MCP（`mcp_server.py`）**
  - stdio JSON-RPC 2.0 服务，`python -m repo_cartographer.mcp_server --root .` 起。

- **Skill**
  - `skills/repo-cartographer/SKILL.md`：教 agent 什么场景该调哪个命令、预算怎么选。

### 已知限制

- 符号抽取是正则启发式，不是 AST。装饰器链、多行签名、宏生成、内联到字符串里的定义**会漏**。
- 页面模板与动态拼接路径（如 `getattr` / `importlib`）的 import 解析做不到，返回 `null`。
- 首次索引大仓库有一次性成本（万级文件量级下需要数十秒到分钟级），索引不预热就等于每次都冷启动。
- 定位是 grep 的**前置筛选**，不是替代。要精确文本匹配仍然用 grep。
- 预算按字节切，可能从一个函数中间切断；预算内拿到的东西需要结合 `truncated` 与 `range` 字段判断完整性。

### 设计决策（写下来防止以后又走回去）

- **不做一次性全局 map**：一次全量 map 会变成对话历史，之后每轮重发，
  总成本是 `单轮成本 × R(R+1)/2`（O(R²)），而单轮本身在大仓库上就越过窗口。全量只能落盘。
- **不做 vector / embedding 检索**：会引入第三方依赖，破坏零依赖前提；纯文本 + 符号表的检索在「找东西在哪」这件事上够用。
- **不发 `bytes_raw` 之外的黑盒结论**：省了多少必须自己算得出来，所以每条回复都带 `cost`。

---

## 版本号说明

- `MAJOR`：JSON 字段语义变更（字段改名、`cost` 缺失、预算档位变化）。
- `MINOR`：新增命令 / 新增语言 / 新增 MCP method。
- `PATCH`：抽取正则修正、性能优化、文档修订。
