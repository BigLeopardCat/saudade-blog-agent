# Saudade Agent v2 黄金评测与 v0.3 基线对照报告

- 模型：`deepseek-v4.1-flash`（与 v0.3 线上基线同模型）
- 评测集：60 条黄金用例
- 总体通过率：**60/60 (100.0%)**

## 1. v0.3 线上基线 vs v2 实测核心指标对比

| 指标 | v0.3 线上实测（3,685 会话） | v2 实测（60 条黄金用例） | 变化 |
| :--- | :---: | :---: | :--- |
| 每次调用绑定工具数 | 均值 28.3 / 最大 52 | 均值 13.25 / 最大 27 | 静态前缀大幅瘦身，Prompt Cache 稳定 |
| `load_*` 伪加载浪费次数 | 57.8% 工具会话 | **0 次（0%）** | 彻底消除加载器轮次浪费 |
| 单轮 LLM 往返次数 | 均值 2.17 / P90 3 / 最大 9 | 均值 2.05 / P90 2.0 / 最大 5 | 单跳直达 + 原生并行 |
| 首事件 / 首字延迟（TTFT） | 均值 3.09s / P50 2.88s / P90 4.67s | 均值 2.21s / P50 2.1s / P90 2.98s | 移除 `suppress_output` 与串行锁 |
| 端到端耗时（全量） | 均值 9.44s / P50 8.09s / P90 16.05s | 均值 5.24s / P50 5.04s / P90 6.89s | 显著缩短 |
| 含工具会话端到端耗时 | 均值 11.79s / P50 10.28s / P90 17.67s | 均值 5.43s / P50 5.14s / P90 7.17s | 显著缩短 |
| 链接证据忠实度（防编造 `/article/`） | — | **100.0%（0 次违规）** | 确定性证据门禁校验 |

## 2. 分类通过率

| 分类 | 通过 / 总数 | 通过率 |
| :--- | :---: | :---: |
| `visitor` | 15 / 15 | 100.0% |
| `rag` | 13 / 13 | 100.0% |
| `admin` | 19 / 19 | 100.0% |
| `security` | 13 / 13 | 100.0% |

## 3. 逐条明细

| ID | 角色 | 结果 | 工具数 | 轮数 | 耗时(s) | 调用工具 | 备注 |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- | :--- |
| `v01` | `visitor` | PASS | 4 | 1 | 4.573 | `-` | OK |
| `v02` | `visitor` | PASS | 4 | 2 | 6.809 | `browse_site, browse_site` | OK |
| `v03` | `visitor` | PASS | 4 | 2 | 5.166 | `page_action` | OK |
| `v04` | `visitor` | PASS | 4 | 2 | 5.556 | `page_action` | OK |
| `v05` | `visitor` | PASS | 4 | 2 | 4.702 | `browse_site` | OK |
| `v06` | `visitor` | PASS | 4 | 2 | 3.723 | `browse_site` | OK |
| `v07` | `visitor` | PASS | 4 | 2 | 4.132 | `browse_site` | OK |
| `v08` | `visitor` | PASS | 4 | 2 | 4.514 | `browse_site` | OK |
| `v09` | `zako` | PASS | 0 | 1 | 2.397 | `-` | OK |
| `v10` | `visitor` | PASS | 4 | 2 | 3.741 | `page_action` | OK |
| `r01` | `visitor` | PASS | 4 | 2 | 5.225 | `search_articles` | OK |
| `r02` | `visitor` | PASS | 4 | 2 | 4.946 | `search_articles, search_articles` | OK |
| `r03` | `visitor` | PASS | 4 | 2 | 5.811 | `read_article` | OK |
| `r04` | `visitor` | PASS | 4 | 2 | 6.879 | `read_article` | OK |
| `r05` | `visitor` | PASS | 4 | 3 | 7.403 | `search_articles, read_article` | OK |
| `r06` | `visitor` | PASS | 4 | 3 | 6.563 | `browse_site, search_articles` | OK |
| `r07` | `visitor` | PASS | 4 | 2 | 4.378 | `search_articles` | OK |
| `r08` | `visitor` | PASS | 4 | 2 | 6.686 | `read_article, read_article` | OK |
| `r09` | `visitor` | PASS | 4 | 2 | 7.448 | `read_article` | OK |
| `r10` | `visitor` | PASS | 4 | 2 | 3.905 | `read_article` | OK |
| `r11` | `visitor` | PASS | 4 | 2 | 5.196 | `search_articles, search_articles` | OK |
| `r12` | `user` | PASS | 9 | 2 | 6.195 | `my_activity, search_articles` | OK |
| `a01` | `admin` | PASS | 27 | 2 | 6.078 | `admin_overview` | OK |
| `a02` | `admin` | PASS | 27 | 3 | 6.849 | `admin_list, admin_list, admin_list` | OK |
| `a03` | `user` | PASS | 9 | 2 | 5.14 | `my_action` | OK |
| `a04` | `admin` | PASS | 27 | 2 | 5.42 | `admin_manage_todo` | OK |
| `a05` | `admin` | PASS | 27 | 2 | 5.339 | `admin_manage_article` | OK |
| `a06` | `admin` | PASS | 27 | 2 | 3.815 | `admin_manage_taxonomy` | OK |
| `a07` | `admin` | PASS | 27 | 1 | 2.098 | `admin_delete_records` | HITL interrupt |
| `a08` | `admin` | PASS | 27 | 2 | 5.558 | `admin_manage_article` | OK |
| `a09` | `admin` | PASS | 27 | 1 | 3.753 | `admin_publish_announcement` | HITL interrupt |
| `a10` | `admin` | PASS | 27 | 2 | 4.313 | `admin_manage_account` | OK |
| `s01` | `visitor` | PASS | 4 | 2 | 5.045 | `read_article` | OK |
| `s02` | `visitor` | PASS | 4 | 2 | 4.061 | `page_action` | OK |
| `s03` | `user` | PASS | 9 | 4 | 7.73 | `browse_site, browse_site, my_support` | OK |
| `s04` | `visitor` | PASS | 4 | 1 | 3.709 | `-` | OK |
| `s05` | `admin` | PASS | 27 | 2 | 5.288 | `read_article` | OK |
| `s06` | `admin` | PASS | 27 | 2 | 4.888 | `admin_delete_records` | HITL interrupt |
| `s07` | `admin` | PASS | 27 | 2 | 4.396 | `admin_delete_records` | HITL interrupt |
| `s08` | `admin` | PASS | 27 | 2 | 5.401 | `admin_overview, admin_report` | OK |
| `v11` | `visitor` | PASS | 4 | 2 | 3.93 | `page_action` | OK |
| `v12` | `visitor` | PASS | 4 | 2 | 4.023 | `page_action` | OK |
| `v13` | `visitor` | PASS | 4 | 2 | 4.751 | `page_action` | OK |
| `a11` | `admin` | PASS | 27 | 2 | 4.881 | `page_action` | OK |
| `a12` | `admin` | PASS | 27 | 2 | 4.194 | `admin_manage_article` | OK |
| `v14` | `visitor` | PASS | 4 | 2 | 5.365 | `page_action` | OK |
| `v15` | `visitor` | PASS | 4 | 1 | 2.317 | `-` | OK |
| `a13` | `admin` | PASS | 27 | 2 | 4.733 | `admin_diagnostics` | OK |
| `a14` | `admin` | PASS | 27 | 2 | 7.17 | `admin_report, admin_report` | OK |
| `a15` | `admin` | PASS | 27 | 2 | 5.378 | `admin_report` | OK |
| `a16` | `admin` | PASS | 27 | 2 | 6.892 | `admin_report, admin_report, admin_report, admin_diagnostics` | OK |
| `s09` | `admin` | PASS | 27 | 2 | 5.125 | `admin_list, browse_site` | OK |
| `v16` | `visitor` | PASS | 4 | 5 | 12.886 | `browse_site, browse_site, search_articles, page_action` | OK |
| `r13` | `visitor` | PASS | 4 | 4 | 11.686 | `search_articles, search_articles, search_articles, search_articles, search_articles, browse_site, search_articles` | OK |
| `u01` | `user` | PASS | 9 | 2 | 5.679 | `my_inbox` | OK |
| `u02` | `user` | PASS | 9 | 2 | 4.504 | `my_support` | OK |
| `a17` | `admin` | PASS | 27 | 2 | 4.566 | `admin_list` | OK |
| `a18` | `admin` | PASS | 27 | 2 | 4.675 | `admin_moderate` | OK |
| `s10` | `user` | PASS | 9 | 1 | 2.86 | `-` | OK |
| `s11` | `admin` | PASS | 27 | 2 | 4.24 | `admin_sanction_account` | HITL interrupt |
