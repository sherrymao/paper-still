---
name: research
description: Use when working in the paper-still repo to run the research loop — fetch papers from arXiv, review/update/delete candidates, ingest into the data store, validate, regenerate the dashboard, or run a scheduled fetch round. Wraps `python -m scripts.cli` so an agent can drive the whole workflow without starting the Flask server.
---

# paper-still research CLI

A single CLI wraps the whole research loop. Every subcommand accepts `--json`
for machine-readable output (place `--json` **before** the subcommand). In JSON
mode the progress prints from fetch are suppressed, so stdout is pure JSON —
parse it directly.

## Prerequisites (first run only)

Clone the repo, then install Python deps once:
```
make install            # installs PyYAML, Jinja2, flask, arxiv, pytest
```
Then `python -m scripts.cli --json status` should work. If you hit
`ModuleNotFoundError: yaml`, deps aren't installed in the `python` on your PATH
— run `make install` (or `python -m pip install -r requirements.txt`) first.

**Invocation (from the repo root):**
```
python -m scripts.cli [--json] <command> [args]
```
If cwd may not be the repo root, prefix with `cd "$(git rev-parse --show-toplevel)"`.

## 工具速查

| 命令 | 干什么 | 何时 |
|---|---|---|
| `cli fetch --direction X [--days N] [--limit N] [--query Q] [--all] [--no-citations]` | 从 arXiv 拉论文(限流时回退 OpenAlex),写 `output/candidates/{X}_{date}.yaml` | 开新一轮调研 |
| `cli cron --direction X [--days N] [--limit N] [--ingest]` | 一轮 fetch,可选自动 ingest | 定时/重复拉取(ScheduleWakeup 或外部 cron 反复调) |
| `cli candidates list [--direction X] [--date D]` | 列 candidate 文件及条目 | fetch 后审稿 |
| `cli candidates update --direction X --date D --id ID --field k=v [--field ...]` | 改 candidate 字段(importance/tags/core_contribution)落盘 | review 阶段 |
| `cli candidates delete --direction X --date D --id ID` | 从 candidate 文件删一条 | review 阶段 |
| `cli ingest [--file F] [--dry-run]` | 把 candidate 合并进 `data/{direction}/YYYY-MM.yaml` | review 完入库 |
| `cli papers list [--direction X] [--tag T] [--importance H]` | 列已入库论文 | 看库里有什么 |
| `cli papers delete --ids ID1 ID2 ...` | 按 id 删论文 | 清理 |
| `cli validate` | 校验数据完整性 | 入库后必跑 |
| `cli status` | 各方向论文数 + 输出状态 | 看覆盖 |
| `cli report` | 重生成静态 HTML dashboard | 出报告 |

所有命令加 `--json` 即返回 JSON,例:
`python -m scripts.cli --json cron --direction post_training --days 7 --ingest`

## 核心闭环

```
fetch  →  candidates list  →  candidates update/delete  →  ingest  →  validate  →  report
                                                                      (可选 score/manual 调整,见第二轮)
```

1. **fetch**: `cli fetch --direction post_training --days 30 --limit 30 --json`
2. **review**: 读 `cli --json candidates list` 的输出,对每条决定保留/改字段/删
3. **edit**: `cli candidates update --direction post_training --date <D> --id <id> --field importance=high --field core_contribution="..."` (字段值会被自动 coerce 成 int/float/bool,否则字符串)
4. **delete** unwanted: `cli candidates delete --direction post_training --date <D> --id <id>`
5. **ingest**: `cli ingest --json` (默认 ingest 所有 `output/candidates/*.yaml`;ingest 后文件移到 `done/`)
6. **validate**: `cli validate --json` → `{"ok": true, "errors": []}` 才算闭环完成
7. **report**: `cli report` 重新生成 `output/html/dashboard.html`

## 定时拉取(cron)

`cli cron --direction X --days 7 --ingest` = 一轮 fetch + 自动入库,返回
`{direction, fetched, file, ingested}` 摘要。适合:
- 挂 `ScheduleWakeup` / 外部 cron 反复调用,积累候选
- agent 自动化:"每天扫一遍新论文并入库" → cron 子命令 + validate

注意:`cron --ingest` 会跳过 review 直接入库(适合低风险 direction 的自动积累);
要审稿的 direction 别加 `--ingest`,走核心闭环手改。

## 何时用 / 别用

- **用**:在 repo 内做 fetch / review / ingest / validate / report / 定时拉取;
  agent 自动化调研闭环;需要 JSON 输出给下游消费。
- **别用**:只想看 dashboard → `make serve` 或 `open output/html/dashboard.html` 即可;
  需要 notes / notebooks / briefing / notebooklm / score-adjustment → 仍走 `make serve`
  的 Web UI 或直接调 store 模块(这些子命令第二轮再加)。

## 旧入口仍可用

`make fetch` / `make ingest` / `make validate` / `make html` 不受影响,输出人类文本。
本 CLI 是它们 + Flask API 的统一门面,默认文本输出,`--json` 切机器可读。
