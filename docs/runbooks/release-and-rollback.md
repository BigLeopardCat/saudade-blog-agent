# 发布、切换与快速回滚应急手册（Runbook）

本手册为 `saudade-blog-agent` 的标准化生产发布、验证与回滚 SOP。下文 `<release-root>`、`<runtime-env>`、`<state-dir>` 均为可移植目录占位符，请替换为实际部署路径。

---

## 1. 发布前门禁（Pre-Flight）

1. **本地与 CI 质量门禁全绿**：
   ```sh
   ./scripts/dev/verify.sh
   ```
   确认 Ruff strict（`C901<=12, PLR0915<=50`）、`mypy --strict` 与离线 pytest 全部通过，且 GitHub Actions（`CI`、`Agent container`、`Dependency audit`、`Contribution policy`）全绿。
2. **跨仓契约对齐（Expand & Contract）**：
   - 若本次变更涉及新的宿主 `/api/v1/*` 接口或委托权限（`permissions.rs`），必须先部署兼容的 `Saudade-Blog` 后端或与博客仓同步切流；
   - 若修改了 `deploy/business-playbook.json`，同步更新外部运行时配置并保持运行账号只读权限（`0640`）。
3. **环境变量核对**：
   - 确认 `<runtime-env>` 已配置独立 `AGENT_ASSERTION_SECRET`、`RUN_SETTLE_SECRET`、`CHECKPOINT_DSN`（独立于博客业务库）；
   - 若启用外部 MCP，确认 `MCP_BLOG_API_TOKEN` 与 `MCP_OAUTH_SIGNING_SECRET` 相互独立。

---

## 2. 原子发布步骤（零停机准备 + 秒级切流）

1. **预构建独立版本目录（不影响线上流量）**：
   ```sh
   DEPLOY_PREPARE_ONLY=1 ./scripts/deploy_release.sh <target-sha> <release-root> <runtime-env> <state-dir>
   ```
   该脚本会创建 `<release-root>/releases/<target-sha>/`、通过 `uv sync --locked --no-dev` 安装锁定依赖并完成字节码预编译，但**不切换 `current` 软链**。
2. **原子切换软链并重启服务**：
   ```sh
   ln -sfn <release-root>/releases/<target-sha> <release-root>/current.new
   mv -Tf <release-root>/current.new <release-root>/current
   sudo systemctl restart saudade-agent.service saudade-scheduler.service
   ```
3. **上线探针验证**：
   ```sh
   systemctl is-active saudade-agent.service saudade-scheduler.service
   curl --noproxy '*' -fsS http://127.0.0.1:8010/ready
   curl --noproxy '*' -fsS http://127.0.0.1:8010/version
   ```
   核对 `/ready` 返回 `ready: true`，`/version` 中的 `sha` 与 `<target-sha>` 一致，且近期日志无启动 Traceback。

---

## 3. 30 秒快速回滚（Rollback）

当 `/ready` 持续失败、关键对话报错率突升或跨仓契约异常时，立即回退 `current` 软链至上一稳定版本：

```sh
ls -lt <release-root>/releases/
ln -sfn <release-root>/releases/<previous-sha> <release-root>/current.new
mv -Tf <release-root>/current.new <release-root>/current
sudo systemctl restart saudade-agent.service saudade-scheduler.service
curl --noproxy '*' -fsS http://127.0.0.1:8010/ready
```

> **数据安全说明**：PostgreSQL Checkpoint（`AsyncPostgresSaver`）、`agent_run`、DBOS 调度表与 `mcp_oauth_clients` / `mcp_oauth_revoked_jti` 均为向前兼容表结构，回退代码版本不会丢失会话历史或 OAuth 撤销记录。

---

## 4. 密钥轮换协同

跨仓共享密钥（`AGENT_ASSERTION_SECRET`、`RUN_SETTLE_SECRET`、`RAG_WEBHOOK_SECRET`）轮换流程与操作顺序见宿主仓 [密钥轮换 Runbook](https://github.com/BigLeopardCat/Saudade-Blog/blob/main/docs/runbooks/secret-rotation.md)。
