# Changelog

本文件格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

本项目只有一条硬性兼容承诺：**已经写进 README 的 JSON 字段名不改**。
命令行为可以优化，`cost` 三件套（`bytes_raw` / `tokens_this_reply` / `saving_pct`）不会消失。

---

## [Unreleased]

### 计划中

- `watch` 命令：常驻监视文件变更，免去手动 `index`。
- `deps --reverse`：反查「谁 import 了我」，用于改动影响面评估。
- `map --group-by dir`：按目录聚合输出，视觉上更接近 IDE 折叠。
- 预算策略从「按字节硬切」升级为「按符号边界切」（先切完整函数，不切半个）。
- MCP 协议层支持 `notifications/progress`，长索引过程可上报进度。
- `scripts/bench.py` 增加真实开源仓库矩阵（`--repos`），输出可复现的 JSON。

### 待验证

- `docs`：README 的「基准」表格目前全部为 `<待 bench.py 填入>`，尚未在真实仓库上跑出稳定数字。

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

- **不做一次性全局 map**：实测在大仓库上全局 map 的 token 花费是负数节省（-247.5%），因为预览成了历史，每轮重发。全量只能落盘。
- **不做 vector / embedding 检索**：会引入第三方依赖，破坏零依赖前提；纯文本 + 符号表的检索在「找东西在哪」这件事上够用。
- **不发 `bytes_raw` 之外的黑盒结论**：省了多少必须自己算得出来，所以每条回复都带 `cost`。

---

## 版本号说明

- `MAJOR`：JSON 字段语义变更（字段改名、`cost` 缺失、预算档位变化）。
- `MINOR`：新增命令 / 新增语言 / 新增 MCP method。
- `PATCH`：抽取正则修正、性能优化、文档修订。
