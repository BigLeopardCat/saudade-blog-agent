# 参与开发

共享会话规则见 [AGENTS.md](AGENTS.md)。Python 3.12+；依赖和工具版本由 `pyproject.toml` 与 `uv.lock` 固定。

下面命令用于 CI 或独立开发环境；共享生产主机优先复用已有工具，运行定向检查。

```sh
uv sync --locked
uv run --frozen pytest -q
node --test frontend/tests/*.test.mjs
```

## 测试边界

默认 pytest 禁止网络连接，忽略部署 `.env`，不调用模型、不连接本机或生产数据库。

- `tests/v2/`：LangGraph 运行时、Runs API 状态机、权限分级、HITL 确认、Hybrid RAG、MCP Server、脱敏与可观测性单测。
- `tests/test_docs_links.py`：文档相对链接与引用路径完整性校验。
- `scripts/ci/chat_stack.py`：跨仓端到端契约演练（真实 `saudade_blog_bin` + `uvicorn agent.main:app` + 临时 PostgreSQL + 本地合成 LLM）。

PostgreSQL 测试只使用显式 `SAUDADE_CKPT_TEST_DSN`、`SAUDADE_SCHEDULING_TEST_DSN`、`SAUDADE_RAG_TEST_DSN` 或 `SAUDADE_TASK_INPUT_TEST_DSN` 指向的可丢弃实例；会创建和清理数据，不能使用部署 DSN。CI 提供临时服务。

聊天挂件检查已纳入公开 CI（`.github/workflows/ci.yml`）。使用 `frontend/.node-version` 指定的 Node 版本，在 `frontend` 下执行 `npm ci --ignore-scripts`、`npm run typecheck`、`npm run check:generated` 与 `npm test`；浏览器布局回归入口为 `frontend/tests/chat-ui.browser.mjs`（`npm run test:browser`），不访问模型和线上 API。

## 验证改动

优先验证用户行为及边界：错误身份拒绝、目标正确、未确认不写入、失败不编造结果、取消和恢复不重复执行。新增工具需要验证完整 ToolNode/middleware 接线，不能只断言函数返回类型。

```sh
uv run --frozen ruff check \
  --select E,F,I,W,B,UP,SIM,ASYNC,C901,PLR0915 \
  --config 'lint.mccabe.max-complexity=12' \
  --config 'lint.pylint.max-statements=50' \
  agent/version.py agent/v2 agent/scheduling mcp_servers eval/v2 tests/v2 scripts/ops/harvest_badcases.py scripts/ops/trace_to_eval.py
uv run --frozen mypy --strict --explicit-package-bases --ignore-missing-imports \
  agent/version.py agent/v2 agent/scheduling mcp_servers eval/v2 scripts/ops/harvest_badcases.py scripts/ops/trace_to_eval.py
uv run --frozen pytest -q tests/v2 tests/test_docs_links.py
bash scripts/dev/package_smoke.sh
```

函数复杂度和语句数由 Ruff C901、PLR0915 直接检查，配置在 `pyproject.toml`。
不维护单独的 AST 计数器或复杂度台账；生成物和冻结报告沿用仓库忽略规则。

真实模型与 52 例黄金评测通过 `.github/workflows/ci.yml` 的 `workflow_dispatch`（`run_live_eval=true`）按需触发，独立于普通 PR CI，见 [评测报告](docs/v2/eval-report-v2.md)。

`Dependency audit` 使用 pip-audit 检查锁定的生产、开发依赖及可选 extras，并以 npm audit
检查组件的生产和开发依赖；不安装这些项目依赖、
不读取运行配置。漏洞服务失败与发现漏洞均阻止该检查通过，原始结果保留为 CI artifact。
Bandit 检查源码安全，两者不能互相替代。本地复现：

```sh
uv export --frozen --all-groups --all-extras --no-emit-project --output-file /tmp/agent-all-requirements.txt
uvx --python 3.12 --from pip-audit==2.10.1 pip-audit --disable-pip --require-hashes \
  -r /tmp/agent-all-requirements.txt
```

pytest 9.2.0 存在[动态属性恢复回归](https://github.com/pytest-dev/pytest/issues/15287)，
会让应用 State 在测试结束后丢失字段，暂时保留已验证版本；Dependabot 仅排除该精确版本。
恢复动态属性的行为回归必须通过后才接受后续升级，安全审计仍覆盖 pytest。

## 提交与评审

采用 [Conventional Commits 1.0](https://www.conventionalcommits.org/en/v1.0.0/)。**提交信息、PR 标题与 PR 正文统一使用英文**（祈使语气、客观简洁）。

```text
type(scope): description
type(scope)!: breaking change description
```

类型使用小写：

`feat` · `fix` · `refactor` · `perf` · `test` · `docs` · `style` · `build` · `ci` · `chore` · `revert`

- 标题不超过 60 个字符，用英文说明最终变化；模块明确时使用小写 scope，如 `chat`、`auth`、`rag`、`ui`、`eval`、`ci`。整个仓库的改动可省略 scope。
- Dependabot 自动 PR 按事件中的真实作者识别，标题可至 256 字符，仍校验类型、格式和单行文本；人工 PR 与主线提交保持 60 字符限制。合并时使用简短的英文 Squash 标题。
- `feat` 表示新增能力，`fix` 表示修复缺陷，`perf` 表示性能或成本改善，`refactor` 表示保持行为的结构调整。`style` 仅用于代码格式，界面变化按功能或修复归类。
- 正文按需用英文说明原因、必要取舍和影响，与标题空一行；可以使用自然段或列表。保留真实贡献者信息和标准 Git trailers。
- 不兼容的接口、配置或数据变化使用 `!` 或 `BREAKING CHANGE:`，并在 PR 中说明迁移与发布顺序。

示例：`fix(chat): restore paused run execution state`、`perf(rag): deduplicate repeated embedding requests`、`docs: update local development guide`。

功能、修复、接口、依赖、数据库和 CI 改动通过 PR。维护者的小范围文档勘误可直接提交主线。分支名描述任务，前缀自定。

PR 标题与主线提交使用同一格式，默认 Squash Merge。PR 内的临时提交不要求逐条整理；合并时由维护者确认最终标题和正文。本地钩子和 CI 共享 `.githooks/commit-msg`；PR 校验标题，主线校验新提交。

PR 描述围绕最终实现：

- 说明具体问题、改动后的行为及必要取舍；小改动一两句话即可。
- 记录实际验证命令、结果及未运行或跳过项。CI 通过、已合并和已部署分别表述。
- 涉及跨仓契约、数据迁移或发布时，列出配套 PR、固定版本、发布顺序和必要回滚步骤；不涉及的模板段落直接删除。
- 关联实际处理的 issue；保持描述与最终差异一致，省略开发过程、废弃方案和与评审无关的工作记录。

提交前检查差异、注释和敏感信息。安全问题按 [SECURITY.md](SECURITY.md) 报告，凭据及真实私有用户内容留在私有环境。

本地安装钩子：`bash scripts/dev/install-hooks.sh`。

## 文档

README 保留定位和起步；`docs/` 解释当前架构、操作与契约，配置默认值以代码和 `.env.example` 为准。重要取舍归入对应架构说明，不为每次修复追加 ADR 或日报。用户可感知的变化汇总至 `CHANGELOG.md`，未来方向写入 `ROADMAP.md`。

使用教程源稿位于 `docs/wiki/`，GitHub Wiki 是发布镜像。仓库的快速开始、配置、兼容要求和
发布验收随代码评审，Wiki 引用其规范，不复制默认值和测试成绩。文档入口与职责见
[文档导航](docs/README.md)。截图使用合成数据，不含真实账号、私信或密钥。

文档修改后运行 `uv run --frozen pytest -q tests/test_docs_links.py` 和 `git diff --check`。
新增规范页加入文档索引；新增教程页加入 Wiki 首页与 `_Sidebar.md`；链接到实现时使用真实源码路径。
方案与未实现能力必须注明状态，实验报告保留固定范围，不能改写成当前版本成绩。

发布 Wiki 时克隆 `git@github.com:BigLeopardCat/saudade-blog-agent.wiki.git`，从经过验证的源码
提交复制 `docs/wiki/*.md` 中的页面。将本仓 `blob/main/`、`tree/main/` 链接固定到这次源码完整提交，
避免评审中的新文档尚未合并而产生断链。核对 Wiki 当前分支、差异与远程更新后单独提交推送；
不强推、不覆盖他人改动、不删除未由本次源稿管理的页面。Wiki 没有普通源码 PR，发布记录应附
来源提交和源码 PR；后续修改先回到源稿，避免双向漂移。
截图目录位于 `docs/wiki/assets`；同步 Wiki 时递归复制 assets，
将相对图片地址转换为 raw.githubusercontent.com/wiki 对应地址，确保网页 Wiki 能加载图片。

## 跨仓协作与交接

本仓主线为 `main`，博客主线为 `main`。优先使用用户指定的基线；每个任务创建独立
工作树，开始和提交前核对仓库、分支与其他会话改动。交接使用已推送分支、完整 commit
和配套 PR，分别记录该版本的检查结果、尚未完成项与真实部署版本。

`.github/host-contract.json` 固定宿主测试源码；博客的 `frontend/widget.lock.json` 固定
本仓看板娘提交及两棵资源子树。两个锁不要求互相指向 HEAD，也不代表生产服务版本。
更新任一组件子树时核对博客 pin；只改 Python 或文档无需同步 widget pin。宿主契约改变
才更新 host lock，且源提交必须已推送、公开可取回。

本地严格跨仓验证可从已有博客仓准备独立候选工作树，在本仓执行：

```sh
BLOG_SOURCE=/path/to/Saudade-Blog
CONTRACT_ROOT="$(mktemp -d /tmp/saudade-host-contract.XXXXXX)"
HOST_REV="$(python3 -c 'import json; print(json.load(open(".github/host-contract.json"))["revision"])')"
git -C "$BLOG_SOURCE" fetch origin "$HOST_REV"
git -C "$BLOG_SOURCE" worktree add --detach "$CONTRACT_ROOT" "$HOST_REV"
test "$(git -C "$CONTRACT_ROOT" rev-parse HEAD)" = "$HOST_REV"
SAUDADE_PARENT_REPO="$CONTRACT_ROOT" SAUDADE_REQUIRE_PARENT=1 uv run --frozen pytest -q
```

完整套件仍交给 CI 或独立开发环境。候选接口联调可以显式选择开发工作树，但须记录其
实际提交和未提交差异，不能称为锁定版本回归。缺少宿主而跳过的用例也不能算通过。

三端协议、鉴权或确认机制变更，在配套 PR 中说明兼容、合并/发布顺序和回滚。
运行凭据、后台委托和操作员登录文件放私有目录；`.env.example` 只保留脱敏字段说明。
