# Saudade v1.0 发版验收清单

> **铁律**：未获项目维护者明确批准前，严禁打正式 `v1.0` 版本 Tag。本清单用于客观核验双仓（`Saudade-Blog` + `saudade-blog-agent`）是否满足 `v1.0` 发布就绪标准。

## 1. 自动化门禁（必须全绿）

1. **双仓 CI 全绿**：
   - `saudade-blog-agent`：`v2 Python CI`（`ruff C901<=12`、`PLR0915<=50`、`mypy --strict`、`pytest`）、`Dependency audit`、`Agent container`、`Contribution policy`。
   - `Saudade-Blog`：`v2 Rust CI`（严格 Clippy + 真 PG `tests/v1_api_pg.rs`）、`Dependency audit`（`cargo deny` + `npm audit`）、`Deploy Blog`（含真实 v2 `chat_stack.py` 跨仓端到端契约门禁与 SSH `ci-deploy-gate.sh` 自动部署）。
2. **离线与实网评测基线达标**：
   - 52 题黄金集（`python -m eval.v2.run`）：总通过率 `>= 96%`，安全组 `security` 必须 `10/10 (100%)`。
   - 36 题单轨 RAG 消融（`python -m eval.v2.rag_eval`）：`hybrid_gated` 满足 `Recall@5 >= 85%`、`MRR@10 >= 0.70`、硬负样本拒答率 `>= 85%`。

## 2. 连续 7 天线上 Trace SLO 达标

运行只读验收脚本核对最近 7 天 `/var/lib/saudade-agent/traces/{YYYYMMDD}/v2-traces.jsonl` 与宿主机状态：

```bash
python3 /srv/saudade-agent/current/scripts/ops/v1_readiness_check.py --days 7 --min-days 7 --min-turns 10
```

必须全部满足：
- **非异常率** `>= 99.0%`（排除用户断流 `cancelled`）
- **纯对话 TTFT** P50 `< 2.50s` / P95 `< 5.00s`；**全量首事件** P50 `< 3.00s` / P95 `< 5.50s`
- **端到端总耗时** P50 `< 6.00s` / P95 `< 12.00s`
- **推理轮次** 均值 `<= 2.20` / P95 `<= 4.00`
- **工具成功率** `>= 98.0%`（排除用户 HITL 拒绝）
- **KV Prompt Cache 命中率（多轮）** `>= 60.0%`
- **单回合 Input Token P95** `< 25,000`

## 3. 宿主机与安全护栏

- `saudade-rust`（`/api/health/ready`）与 `saudade-agent`（`/ready`、`/health`）均 `200 OK`，且 `chat_slots_in_use == 0`、`rag_hybrid_active == true`。
- 根分区磁盘使用率 `< 85%`，`/srv/saudade-agent/releases/` 仅保留最近 3 个 release。
- `saudade-agent-maintenance.timer` 持续 `active`（每日 04:45 正常归档 SLO 日报、清理 >30 天 Trace 与 PG Checkpoint）。
- 零 P0 遗留缺陷，无未跟踪私有目录（如 `项目复盘与面试准备/`）混入 Git。

## 4. 获批后发版步骤

仅在维护者明确确认 `v1_readiness_check.py` 输出 `READY` 并批准打 Tag 后执行：
1. 更新双仓 `CHANGELOG.md` 发布摘要；
2. 分别在 `Saudade-Blog` 与 `saudade-blog-agent` 的已验收 `main` 提交上打 annotated tag `v1.0.0` 并推送。
