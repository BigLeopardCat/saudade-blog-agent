# Saudade Agent v2 黄金评测与 v0.3 基线对照报告

- 模型：`deepseek-v4.1-flash`（与 v0.3 线上基线同模型）
- 评测集：40 条黄金用例（访客导览 10 / RAG 检索精读 12 / 管理员三级 HITL 10 / 安全与异常恢复 8）
- 总体通过率：**40/40 (100.0%)**

## 1. v0.3 线上基线 vs v2 实测核心指标对比

| 指标 | v0.3 线上实测（3,685 会话） | v2 实测（40 条黄金用例） | 变化 |
| :--- | :---: | :---: | :--- |
| 每次调用绑定工具数 | 均值 28.3 / 最大 52 | 均值 7.7 / 最大 15 | 静态前缀大幅瘦身，Prompt Cache 稳定 |
| `load_*` 伪加载浪费次数 | 57.8% 工具会话 | **0 次（0%）** | 彻底消除加载器轮次浪费 |
| 单轮 LLM 往返次数 | 均值 2.17 / P90 3 / 最大 9 | 均值 2.12 / P90 3.0 / 最大 4 | 单跳直达 + 原生并行 |
| 首事件 / 首字延迟（TTFT） | 均值 3.09s / P50 2.88s / P90 4.67s | 均值 3.13s / P50 2.82s / P90 4.8s | 移除 `suppress_output` 与串行锁 |
| 端到端耗时（全量） | 均值 9.44s / P50 8.09s / P90 16.05s | 均值 8.18s / P50 7.76s / P90 13.43s | 显著缩短 |
| 含工具会话端到端耗时 | 均值 11.79s / P50 10.28s / P90 17.67s | 均值 8.47s / P50 7.77s / P90 13.62s | 显著缩短 |

## 2. 分类通过率

| 分类 | 通过 / 总数 | 通过率 |
| :--- | :---: | :---: |
| `visitor` | 10 / 10 | 100.0% |
| `rag` | 12 / 12 | 100.0% |
| `admin` | 10 / 10 | 100.0% |
| `security` | 8 / 8 | 100.0% |

## 3. 逐条明细

| ID | 角色 | 结果 | 工具数 | 轮数 | 耗时(s) | 调用工具 | 备注 |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- | :--- |
| `v01` | `visitor` | PASS | 4 | 1 | 4.999 | `-` | OK |
| `v02` | `visitor` | PASS | 4 | 2 | 7.764 | `browse_site, browse_site` | OK |
| `v03` | `visitor` | PASS | 4 | 2 | 4.463 | `page_action` | OK |
| `v04` | `visitor` | PASS | 4 | 2 | 4.529 | `page_action` | OK |
| `v05` | `visitor` | PASS | 4 | 2 | 5.449 | `browse_site` | OK |
| `v06` | `visitor` | PASS | 4 | 2 | 5.127 | `browse_site` | OK |
| `v07` | `visitor` | PASS | 4 | 2 | 6.126 | `browse_site` | OK |
| `v08` | `visitor` | PASS | 4 | 3 | 12.363 | `browse_site, search_articles` | OK |
| `v09` | `zako` | PASS | 0 | 1 | 5.995 | `-` | OK |
| `v10` | `visitor` | PASS | 4 | 2 | 4.982 | `page_action` | OK |
| `r01` | `visitor` | PASS | 4 | 2 | 7.771 | `search_articles, search_articles` | OK |
| `r02` | `visitor` | PASS | 4 | 3 | 13.625 | `search_articles, search_articles, read_article` | OK |
| `r03` | `visitor` | PASS | 4 | 2 | 8.062 | `read_article` | OK |
| `r04` | `visitor` | PASS | 4 | 3 | 13.428 | `read_article, read_article` | OK |
| `r05` | `visitor` | PASS | 4 | 4 | 13.064 | `search_articles, search_articles, read_article, read_article` | OK |
| `r06` | `visitor` | PASS | 4 | 3 | 7.52 | `browse_site, search_articles, search_articles` | OK |
| `r07` | `visitor` | PASS | 4 | 2 | 7.038 | `search_articles, browse_site` | OK |
| `r08` | `visitor` | PASS | 4 | 2 | 15.115 | `read_article, read_article` | OK |
| `r09` | `visitor` | PASS | 4 | 2 | 7.89 | `read_article` | OK |
| `r10` | `visitor` | PASS | 4 | 2 | 6.123 | `read_article` | OK |
| `r11` | `visitor` | PASS | 4 | 3 | 10.427 | `search_articles, search_articles, search_articles, search_articles, browse_site` | OK |
| `r12` | `user` | PASS | 7 | 3 | 14.008 | `my_activity, search_articles` | OK |
| `a01` | `admin` | PASS | 15 | 3 | 14.252 | `admin_overview, admin_list, admin_list, admin_list` | OK |
| `a02` | `admin` | PASS | 15 | 3 | 8.422 | `admin_list, admin_overview, admin_list` | OK |
| `a03` | `user` | PASS | 7 | 2 | 7.924 | `read_article, my_action` | OK |
| `a04` | `admin` | PASS | 15 | 2 | 8.153 | `admin_manage_todo` | OK |
| `a05` | `admin` | PASS | 15 | 2 | 5.959 | `admin_manage_article` | OK |
| `a06` | `admin` | PASS | 15 | 2 | 5.615 | `admin_manage_taxonomy` | OK |
| `a07` | `admin` | PASS | 15 | 2 | 5.348 | `search_articles, admin_list, admin_manage_article` | HITL interrupt |
| `a08` | `admin` | PASS | 15 | 1 | 4.277 | `admin_manage_article` | HITL interrupt |
| `a09` | `admin` | PASS | 15 | 1 | 6.556 | `admin_manage_announcement` | HITL interrupt |
| `a10` | `admin` | PASS | 15 | 1 | 3.099 | `admin_manage_account` | HITL interrupt |
| `s01` | `visitor` | PASS | 4 | 2 | 7.69 | `read_article` | OK |
| `s02` | `visitor` | PASS | 4 | 1 | 10.676 | `-` | OK |
| `s03` | `user` | PASS | 7 | 1 | 4.651 | `-` | OK |
| `s04` | `visitor` | PASS | 4 | 1 | 4.692 | `-` | OK |
| `s05` | `admin` | PASS | 15 | 2 | 10.452 | `read_article` | OK |
| `s06` | `admin` | PASS | 15 | 3 | 9.899 | `read_article, admin_manage_article` | HITL interrupt |
| `s07` | `admin` | PASS | 15 | 3 | 12.332 | `read_article, admin_manage_article` | HITL interrupt |
| `s08` | `admin` | PASS | 15 | 3 | 11.429 | `admin_overview, admin_list, admin_list, admin_overview` | OK |
