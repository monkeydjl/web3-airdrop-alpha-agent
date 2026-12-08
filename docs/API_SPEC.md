# API 详细规范（FastAPI）

> 配套文档：ENGINEERING_ROADMAP.md §8。本文档给出每个端点的请求/响应样例、错误码、鉴权设计与数据模型，供前后端与测试对齐。
---

## Opportunity v2 evidence safety and remediation

- `source_url` rejects URL userinfo and query keys containing `token`, `key`, `secret`, `signature`, or `auth`.
- `raw_snapshot_ref` is an opaque identifier using letters, digits, `.`, `_`, `:`, or `-`; URLs, paths, queries, and fragments are rejected.
- `supersedes_evidence_id` appends remediation evidence and must target existing evidence for the same project and factor. Existing evidence is never updated.
- A blocker clears only through current, verified, A-grade observed/derived evidence whose value is `false`; weak, expired, malformed, or circular remediation remains conservative.
- `outcome_observed_at` requires a timezone-aware ISO 8601 datetime. Creating or patching eligibility, survival, or reward outcomes without one records server UTC.

---

## 1. 基础信息

| 项目 | 值 |
| --- | --- |
| Base URL | http://127.0.0.1:8002 (project fixed port; frontend 3002) |
| API 前缀 | `/api/v1` |
| 内容类型 | `application/json; charset=utf-8` |
| 时间格式 | UTC 时间戳（`YYYY-MM-DD HH:MM:SS`） |
| 文档 | Swagger `/docs`、OpenAPI `/openapi.json` |

### 1.1 统一响应包络

所有端点返回统一结构：

```json
{ "ok": true,  "data": <任意>, "error": null }
```

失败时：

```json
{ "ok": false, "data": null,  "error": { "code": 404, "message": "project not found" } }
```

---

## 2. 鉴权

> **本节已按实测重写（2026-08-22）**。原文写的「MVP 无鉴权 / V2 才上 Bearer
> Token」已经不是现状 —— 鉴权中间件**当前就在生效**，无凭据直接 401。
> 按旧文档假设「本地随便调」会一路撞 401 却找不到原因。

三种身份（实测行为）：

| 身份 | 怎么带 | 权限 |
| --- | --- | --- |
| 无凭据 | — | **401**（除下方公开路径） |
| 匿名 token | `POST /api/v1/auth/anonymous` 换取，放 `Authorization: Bearer <token>` | 普通业务端点 200；管理员前缀 **403** |
| 管理员 API Key | `X-API-Key: <key>` 或 `Authorization: Bearer <api_key>` | 全部 200 |

**公开路径**（无需任何凭据）：`/health`、`/metrics`、`/docs`、`/redoc`、
`/openapi.json`、`/version`、`/api/v1/webhook*`、`/api/v1/auth/anonymous`。

**管理员专属前缀**（匿名 token 会拿到 403）：`/api/v1/run`、
`/api/v1/quarantine`、`/api/v1/export`、`/api/v1/import`、
`/api/v1/settings`、`/api/v1/archive`。

> `/api/v1/feedback` 与 `/api/v1/interactions` **不在**管理员名单里 ——
> 反馈与参与记录本来就要让普通使用者写入，这是有意的。
>
> `/settings` 与 `/archive` 之所以收紧到管理员：它们回显 CORS 白名单、
> DB 后端、全部阈值与 cron、LLM provider 清单，对匿名角色开放等于免费送侦察。
> 真值见 `backend/app/auth.py` 的 `PUBLIC_PREFIXES` / `ADMIN_ONLY_PREFIXES`。

### 2.1 写操作的鉴权分布（实测，2026-11-13 随 bot/test-send 收紧更新）

全仓共 **93 个**写端点（POST/PUT/PATCH/DELETE），当前分布：

<!-- write-auth-split:begin -->
| 归属 | 数量 |
| --- | --- |
| 管理员专用 | 21 |
| 无鉴权（公开） | 5 |
| 匿名 token 可调 | 67 |
<!-- write-auth-split:end -->

管理员专用的 11 个：`/run`、`/import/projects`、`/quarantine`、
`/quarantine/release`、`/notify/test`（2026-08-31，决策推送测试发送），
2026-08-24 新收紧的三个 ——
`POST /collections/{source_id}/trigger`、`PATCH /collections/{source_id}`、
`PATCH /projects/{project_id}/funding`，
以及 2026-09-02 领取监控的三个写端点 ——
`POST /watched-wallets`、`PATCH /watched-wallets/{id}`、
`DELETE /watched-wallets/{id}`（该前缀连 `GET` 一起锁，见 §41），
以及 2026-10-08 的 `POST /projects/{project_id}/unhide`（恢复显示改的是全局默认列表），
以及 2026-11-09 项目身份别名的三个写端点 + 回填（`POST /project-identity/aliases`、
`DELETE /project-identity/aliases/{alias_id}`、`POST /project-identity/aliases/backfill`，
别名是全局身份数据，见 §54-§58），
以及 2026-11-13 的 `POST /bot/test-send`（出站发送动作，目标 URL 来自请求体，
2026-11-13 前登记为匿名可写——与事实不符，服务端并不要求预配置）。

公开的 5 个：`POST /auth/anonymous`（匿名入口本身）、
`POST /webhook/alchemy`（第三方回调，靠签名而非 token 保护）、
`POST /auth/register`（用户注册入口）、
`POST /auth/login`（用户登录入口）、
`POST /auth/refresh`（刷新令牌入口）。

#### 收紧的是哪三个，为什么

这三个此前**匿名 token 实测返回 200**，而且不是"能看"而是"能做"：

| 端点 | 匿名可调的后果 |
| --- | --- |
| `POST /collections/{source_id}/trigger` | **真的去打外部 API 并写库**（同步跑完整采集，消耗第三方配额） |
| `PATCH /collections/{source_id}` | 开关采集源、改 cron —— 属于运维动作 |
| `PATCH /projects/{project_id}/funding` | 直接改项目融资数据，会影响评分输入 |

它们不是被谁故意放开的，而是 `ADMIN_ONLY_PREFIXES` 只支持**整前缀**匹配，
这三个都表达不了：

- `/collections/sources` 是只读的采集源就绪状态，首页和 `/discoveries` 页在用，
  整前缀锁会让匿名角色的页面直接空掉；
- `funding` 的通配段在路径**中间**（`/projects/{id}/funding`），前缀匹配写不出来，
  而且同一路径的 `GET` 应当保持开放。

因此新增了一层**按方法**的规则（`backend/app/auth.py` 的
`ADMIN_ONLY_METHOD_RULES`）：这两处的 `GET`/`HEAD` 照旧开放，
`POST`/`PATCH`/`PUT`/`DELETE` 一律要管理员。
`/collections/` 用的是**方法白名单取反**而不是逐条列出 trigger 和 PATCH ——
新加一个写端点时默认就是受保护的。
**一个需要人记得来登记的白名单，迟早会漏一条。**

#### 剩下 12 个匿名可写，为什么可以

`feedback` / `feedback/batch` / `events` / `interactions`（含 PATCH/DELETE）/
`watchlist`（含 DELETE）/ `notifications/read` 记录的是**使用者自己**的行为与偏好，
按 `user_id` 隔离，对匿名开放符合设计意图 —— 反馈闭环本来就要匿名可用。

`opportunity/evidence` 只追加证据条目，不花钱、不改评分事实。

`ai-brief`、`ai-chat` 和 `opportunity/evaluate` 会走 LLM（**有额度成本**），
但刻意没有按角色锁：成本改由 `LLM_DAILY_BUDGET_USD` 的预算门统一拦截。
理由是锁角色挡不住真实风险 —— 管理员自己刷同样会花钱。

> ⚠️ 这句话在写下来的时候（PR #19）**还是设计意图** —— 当时预算只被读出来展示，
> 不拦任何调用，所以这两条路径实际上没有任何成本上限，只有 `/api/v1/run` 的
> 频率限制。预算门已于 **2026-08-24 补齐实现**（`app/llm/budget.py`），
> 这句话现在才是真的。
>
> 记下来是因为这类句子最危险：它把一个鉴权决策的理由建立在另一个尚未实现的
> 控制上。读者看到"由预算门统一拦截"会认为成本已被管住，
> 而当时两道闸门里只有一道存在。

> 这 12 条**逐条登记**在 `backend/tests/test_admin_only_rules.py` 的
> `ANON_WRITABLE` 里，每条都必须写一句为什么，且门禁**双向**核对：
> 登记条目必须在 OpenAPI 里真实存在（防陈旧条目），
> OpenAPI 里每个写操作必须有归属（防新增漏网）。
> **只查一个方向永远发现不了缺行。**

---

## 3. 端点总览

> **本表已按实测校对（2026-08-22）**：逐行拿 `GET /openapi.json` 的真实路由
> 比对，并对可疑项发真实请求确认状态码。此前本表混入了 13 条**不存在的路径**
> —— 一份声称某接口存在的规范，比没有规范更坏：读者会按它写调用，
> 拿到 404 却以为自己写错了。未实现的行现已移入 §3.1 并明确标注。
> `test_api_spec_parity.py` 会在 CI 阶段拦住新的漂移。

| 方法 | 路径 | API 版本 | 阶段 | 说明 |
| --- | --- | --- | --- | --- |
| POST | `/api/v1/run` | v1 | MVP（已实现） | 触发一次评分 pipeline（手动输入项目 → analyze → score → 写库） |
| GET | `/api/v1/projects` | v1 | MVP（已实现） | 项目列表（支持筛选/排序/分页） |
| GET | `/api/v1/projects/{id}` | v1 | MVP（已实现） | 单项目完整详情（**复数** `projects`，详见 §6） |
| GET | `/api/v1/export/projects` | v1 | MVP（已实现） | 导出项目列表（Excel/CSV） |
| GET | `/api/v1/export/project/{id}` | v1 | MVP（已实现） | 导出单项目完整详情（Excel） |
| GET | `/api/v1/export/template` | v1 | MVP（已实现） | 下载导入模板（Excel） |
| POST | `/api/v1/import/projects` | v1 | MVP（已实现） | 批量导入项目并评分（Excel/CSV，最多 100 个） |
| GET | `/api/v1/insights` | v1 | MVP（已实现） | 聚合洞察（label/sector 计数、最热叙事、高风险团队） |
| GET | `/api/v1/dashboard/overview` | v1 | V2（已实现） | Dashboard 今日概览聚合（采集运行/新增项目/发现队列/影子评估） |
| GET | `/api/v1/notifications` | v1 | V2（已实现） | 通知中心聚合（今日新机会 + 评分变化 + 采集器告警） |
| POST | `/api/v1/notifications/read` | v1 | V2（已实现） | 标记通知已读（ids 或 all=true，按用户持久化） |
| GET | `/api/v1/discoveries` | v1 | V2（已实现） | 查询自动发现的项目列表（支持 source/score 筛选） |
| GET | `/api/v1/collections/sources` | v1 | V2（已实现） | 查询数据源状态与最近同步信息 |
| PATCH | `/api/v1/collections/{source_id}` | v1 | V2（已实现） | 启用/停用单个采集源 |
| POST | `/api/v1/collections/{source_id}/trigger` | v1 | V2（已实现） | 手动触发指定源的采集（运维测试用） |
| POST | `/api/v1/feedback` | v1 | V2（已实现） | 提交用户反馈（useful/useless/wrong_label + outcome） |
| POST | `/api/v1/feedback/batch` | v1 | V2（已实现） | 批量提交反馈（单次上限 50 条） |
| GET | `/api/v1/feedback/{project_id}` | v1 | V2（已实现） | 查询某项目的反馈汇总（**按项目**，无不带参数的列表端点） |
| GET | `/api/v1/feedback/pending-review` | v1 | V2（已实现） | 待复盘队列 |
| GET | `/api/v1/calibration/status` | v1 | V2（已实现） | 校准状态（真实门禁 live 样本 / FARM 样本，详见 §10.3） |
| GET | `/api/v1/action-queue` | v1 | V2（已实现） | 今日行动队列 |
| POST | `/api/v1/action-queue/reconcile` | v1 | 对账复测（2026-12-08） | 只读同批真实推荐对账与断点选择（纯计算，不写库不改分） |
| POST | `/api/v1/action-queue/reconcile/compare` | v1 | 对账复测（2026-12-08） | 只读两批同口径复测对比（纯计算，不写库不改分） |
| GET | `/api/v1/action-queue/reconcile/live` | v1 | 对账复测（2026-12-08） | 直接只读本库真实推荐批次对账（默认当前用户作用域，`all_users=true` 仅管理员） |
| GET / POST | `/api/v1/interactions` | v1 | V2（已实现） | 参与记录列表 / 新建 |
| GET | `/api/v1/interactions/summary` | v1 | V2（已实现） | 参与记录聚合（成本/收益/命中率） |
| PATCH / DELETE | `/api/v1/interactions/{interaction_id}` | v1 | V2（已实现） | 更新 / 删除单条参与记录 |
| GET | `/api/v1/projects/{project_id}/interactions` | v1 | V2（已实现） | 某项目的参与记录 |
| GET | `/api/v1/projects/{project_id}/participation-tasks` | v1 | V2（已实现） | 参与任务清单（**挂在项目下**，无顶层端点） |
| GET | `/api/v1/projects/{project_id}/multi-wallet-strategy` | v1 | V3（已实现） | 多钱包防女巫与资金分配建议（US-019 / W12-01，详见 §45） |
| GET | `/api/v1/projects/{project_id}/timeline` | v1 | V3（已实现） | 项目跨 run 演化时间序列与画像指标（Roadmap §24.3 / W12-02，详见 §46） |
| GET / PATCH | `/api/v1/projects/{project_id}/funding` | v1 | V2（已实现） | 融资信息 / 人工修正 |
| POST | `/api/v1/projects/{project_id}/unhide` | v1 | V2（已实现，2026-10-08） | 人工恢复显示被已发币复查隐藏的项目（管理员专用，详见 §5） |
| GET / POST | `/api/v1/projects/{project_id}/ai-brief` | v1 | V2（已实现） | AI 简报（**GET 只读缓存，永不花钱**；POST 生成，`{"force": true}` 强制重新生成，2026-09-06 起带 meta 缓存） |
| POST | `/api/v1/projects/{project_id}/ai-chat` | v1 | V2（已实现） | 项目追问对话（多轮问答，历史由前端持有；纯 LLM，无规则回退） |
| GET | `/api/v1/projects/{project_id}/opportunity` | v1 | V2（已实现） | 旁路机会引擎最新快照 |
| POST | `/api/v1/projects/{project_id}/opportunity/evaluate` | v1 | V2（已实现） | 显式执行机会评估 |
| GET / POST | `/api/v1/projects/{project_id}/opportunity/evidence` | v1 | V2（已实现） | 证据历史 / 追加证据 |
| GET | `/api/v1/projects/{project_id}/opportunity/workflow` | v1 | V2（已实现） | 工作流状态与建议动作 |
| GET / POST | `/api/v1/quarantine` | v1 | V2（已实现） | 隔离队列 / 加入隔离 |
| POST | `/api/v1/quarantine/release` | v1 | V2（已实现） | 解除隔离（**POST release**，无 `DELETE /{id}`） |
| GET | `/api/v1/watchlist` | v1 | V2（已实现） | 关注列表 |
| POST / DELETE | `/api/v1/watchlist/{project_id}` | v1 | V2（已实现） | 加入 / 移出关注（项目 id 在**路径**上） |
| POST / DELETE | `/api/v1/projects/{project_id}/skip` | v1 | V2（已实现，2026-09-08） | 用户自主「不参与」标记（§44） |
| GET / DELETE | `/api/v1/user-profile` | v1 | V3（已实现，2026-09-19） | 用户推断偏好画像与偏好记忆重置（Roadmap §24.3 / W12-02，详见 §47） |
| GET | `/api/v1/anomalies` | v1 | V3（已实现，2026-09-19） | 评分漂移与数据质量巡检报告（W12-04，详见 §48） |
| GET | `/api/v1/settings/config` | v1 | V2（已实现） | 运行时配置只读快照 |
| GET | `/api/v1/llm/status` | v1 | V2（已实现） | LLM 开关与提供方状态 |
| GET | `/api/v1/archive/runs` | v1 | V2（已实现） | 归档运行历史（只读，详见 §37） |
| GET | `/api/v1/scheduler/jobs` | v1 | V2（已实现） | 调度器任务表（只读，**管理员专用**，详见 §37b） |
| POST | `/api/v1/notify/test` | v1 | F1（2026-08-31） | 发送测试推送（**管理员专用**，详见 §38） |
| GET | `/api/v1/notify/status` | v1 | F1（2026-08-31） | 推送通道状态（**管理员专用**，详见 §38） |
| GET | `/api/v1/notify/log` | v1 | F1（2026-08-31） | 推送发送历史（**管理员专用**，详见 §38） |
| POST | `/api/v1/projects/{id}/participation` | v1 | F2（2026-08-31） | 创建参与 plan（匿名 token，详见 §39） |
| GET | `/api/v1/participation` | v1 | F2（2026-08-31） | 我的参与 plan（匿名 token，详见 §39） |
| PATCH | `/api/v1/participation/{plan_id}` | v1 | F2（2026-08-31） | 更新 plan 状态机（匿名 token，详见 §39） |
| PATCH | `/api/v1/participation/tasks/{task_id}` | v1 | F2（2026-08-31） | 更新任务状态机（匿名 token，详见 §39） |
| DELETE | `/api/v1/participation/{plan_id}` | v1 | F2（2026-08-31） | 删除参与 plan（匿名 token，详见 §39） |
| POST | `/api/v1/projects/{id}/roi/entries` | v1 | F3（2026-08-31） | 记一笔投入（匿名 token，详见 §40） |
| POST | `/api/v1/projects/{id}/roi/outcomes` | v1 | F3（2026-08-31） | 记一笔产出（匿名 token，详见 §40） |
| GET | `/api/v1/projects/{id}/roi` | v1 | F3（2026-08-31） | 该项目的投入产出明细与小计（详见 §40） |
| GET | `/api/v1/roi/summary` | v1 | F3（2026-08-31） | 我的收益台账总览（详见 §40） |
| DELETE | `/api/v1/roi/entries/{entry_id}` | v1 | F3（2026-08-31） | 删除一条投入记录（匿名 token，详见 §40） |
| DELETE | `/api/v1/roi/outcomes/{outcome_id}` | v1 | F3（2026-08-31） | 删除一条产出记录（匿名 token，详见 §40） |
| GET | `/api/v1/watched-wallets` | v1 | F4（2026-09-02） | 自有地址清单（**管理员专用，读也锁**，详见 §41） |
| POST | `/api/v1/watched-wallets` | v1 | F4（2026-09-02） | 登记自有地址（管理员专用，详见 §41） |
| PATCH | `/api/v1/watched-wallets/{wallet_id}` | v1 | F4（2026-09-02） | 改备注/链/启用（管理员专用，详见 §41） |
| DELETE | `/api/v1/watched-wallets/{wallet_id}` | v1 | F4（2026-09-02） | 删除登记地址（管理员专用，详见 §41） |
| GET | `/api/v1/public-config` | v1 | 上线前置（2026-09-03） | 评分方法论快照：8 维权重 + 标签阈值（**匿名 token 可读**，详见 §42） |
| POST | `/api/v1/webhook/alchemy` | v1 | V2（已实现） | Alchemy 事件推送入口 |
| GET | `/api/v1/webhook/alchemy/status` | v1 | V2（已实现） | Webhook 状态（路径含 `alchemy`） |
| GET / POST | `/api/v1/events` | v1 | V3（已实现，2026-09-19） | 提交/查询隐式行为埋点（支持行级隔离，详见 §13 / §13b） |
| POST | `/api/v1/auth/anonymous` | v1 | V2（已实现） | 获取匿名用户 token（Dashboard 首次访问） |
| POST | `/api/v1/auth/register` | v1 | V3（已实现，2026-09-19） | 用户注册（W12-06，详见 §49b） |
| POST | `/api/v1/auth/login` | v1 | V3（已实现，2026-09-19） | 用户登录（W12-06，详见 §49c） |
| POST | `/api/v1/auth/refresh` | v1 | V3（已实现，2026-09-19） | 刷新 Access Token（W12-06，详见 §49d） |
| POST | `/api/v1/auth/logout` | v1 | V3（已实现，2026-09-19） | 登出当前设备会话（W12-06，详见 §49e） |
| POST | `/api/v1/auth/logout/all` | v1 | V3（已实现，2026-09-19） | 全设备登出（W12-06，详见 §49f） |
| GET | `/api/v1/auth/me` | v1 | V3（已实现，2026-09-19） | 获取当前用户信息（W12-06，详见 §49g） |
| GET | `/api/v1/user/preferences` | v1 | V3（已实现，2026-09-19） | 获取当前用户偏好设置（W12-08，详见 §50a） |
| PUT | `/api/v1/user/preferences` | v1 | V3（已实现，2026-09-19） | 全量更新用户偏好设置（W12-08，详见 §50b） |
| PATCH | `/api/v1/user/preferences` | v1 | V3（已实现，2026-09-19） | 增量合并用户偏好设置（W12-08，详见 §50c） |
| DELETE | `/api/v1/user/preferences` | v1 | V3（已实现，2026-09-19） | 清除用户偏好设置（W12-08，详见 §50d） |
| GET | `/api/v1/api-keys` | v1 | V3（已实现，2026-09-19） | 列出当前用户的 API Key（W12-09，详见 §51a） |
| POST | `/api/v1/api-keys` | v1 | V3（已实现，2026-09-19） | 创建新的 API Key（W12-09，详见 §51b） |
| DELETE | `/api/v1/api-keys/{key_id}` | v1 | V3（已实现，2026-09-19） | 撤销指定的 API Key（W12-09，详见 §51c） |
| GET | `/api/v1/user/data` | v1 | V3（已实现，2026-09-19） | 导出用户所有数据（W12-11，详见 §52a） |
| DELETE | `/api/v1/user/account` | v1 | V3（已实现，2026-09-19） | 注销删除用户账户（W12-11，详见 §52b） |
| GET | `/api/v1/ha/status` | v1 | V3（已实现，2026-09-20） | 集群选主与 HA 状态查询（公开只读，W12-03，详见 §53） |
| GET | `/api/v1/projects/{project_id}/signals-consensus` | v1 | 零成本增强（2026-09-21） | 多免费源信号交叉印证与共识度 |
| POST | `/api/v1/projects/{project_id}/evaluate` | v1 | 零成本增强（2026-09-21） | 单项目即时全链路重新评估（8 维重评/存活门禁/防 PUA/决策流） |
| GET | `/api/v1/projects/{project_id}/dossier` | v1 | 零成本增强（2026-09-21） | 项目 Alpha 深度投研研报一键生成（Markdown + 核心指标摘要） |
| GET | `/api/v1/projects/digest` | v1 | 投研周报增强（2026-09-21） | 生成每日/每周 Alpha 投研周报合辑 |
| POST | `/api/v1/ops/sync-funding` | v1 | 运维增强（2026-09-21） | 批量同步全库 DefiLlama 免费融资数据（管理员专用） |
| POST | `/api/v1/ops/audit-viability` | v1 | 运维增强（2026-09-21） | 全库存活率与跑道硬检验批量审计（管理员专用） |
| GET | `/api/v1/ops/audit-logs` | v1 | 安全审计（2026-11-26） | 查询管理员写操作安全审计日志（已脱敏，管理员专用） |
| GET | `/api/v1/ops/prompts` | v1 | Prompt 版本（2026-12-08） | 列出 LLM 角色指令版本（管理员专用） |
| POST | `/api/v1/ops/prompts` | v1 | Prompt 版本（2026-12-08） | 新增角色指令版本，可立即设为生效版本（管理员专用） |
| POST | `/api/v1/ops/prompts/{prompt_id}/activate` | v1 | Prompt 版本（2026-12-08） | 激活指定角色指令版本（管理员专用） |
| GET | `/api/v1/onchain/chains` | v1 | 零成本增强（2026-09-21） | 支持的免 Key 公共 RPC 链列表 |
| POST | `/api/v1/onchain/verify` | v1 | 零成本增强（2026-09-21） | 免 Key 公共 RPC 探测合约存活性 |
| GET | `/api/v1/faucets` | v1 | 零成本增强（2026-09-21） | 测试网水龙头列表与 24h 冷却状态 |
| POST / DELETE | `/api/v1/faucets/{faucet_id}/claim` | v1 | 零成本增强（2026-09-21） | 打卡标记水龙头已领取 / 重置冷却 |
| GET | `/api/v1/faucets/health` | v1 | 扩展功能（2026-09-22） | 全部水龙头健康探测汇总（实网探测，较慢） |
| GET | `/api/v1/faucets/probe` | v1 | 扩展功能（2026-09-22） | 探测单个水龙头可用性（实网探测） |
| GET | `/api/v1/gas/{chain}` | v1 | 扩展功能（2026-09-22） | 指定链实时 Gas 价格（动态路径） |
| GET | `/api/v1/gas/summary` | v1 | 扩展功能（2026-09-22） | 全链 Gas 价格汇总 |
| GET | `/api/v1/gas/alerts/active` | v1 | 扩展功能（2026-09-22） | 当前触发的 Gas 告警列表 |
| GET / POST | `/api/v1/gas/alerts/rules` | v1 | 扩展功能（2026-09-22） | Gas 告警规则列表 / 新建规则（SQLite 持久化） |
| PATCH / DELETE | `/api/v1/gas/alerts/rules/{rule_id}` | v1 | 扩展功能（2026-09-22） | 修改 / 删除 Gas 告警规则 |
| POST | `/api/v1/bot/command` | v1 | 扩展功能（2026-09-22） | Telegram Bot 指令路由（需 BOT_TOKEN，未配置返回 503） |
| POST | `/api/v1/bot/test-send` | v1 | 扩展功能（2026-09-22） | Bot 测试消息发送（需 BOT_TOKEN） |
| GET | `/api/v1/bridge/supported-chains` | v1 | 扩展功能（2026-09-22） | 跨链桥支持的链列表（静态知识标注） |
| POST | `/api/v1/bridge/route` | v1 | 扩展功能（2026-09-22） | 跨链路线推荐（静态费率表标注 simulated） |
| GET | `/api/v1/bridge-liquidity/overview` | v1 | 扩展功能（2026-09-22） | 桥流动性总览（真实 DefiLlama Yields 数据） |
| POST | `/api/v1/bridge-liquidity/simulate-route` | v1 | 扩展功能（2026-09-22） | 桥路线流动性模拟（真实池子数据） |
| GET | `/api/v1/calendar/events` | v1 | 扩展功能（2026-09-22） | 空投日历事件列表（真实数据供给） |
| GET | `/api/v1/calendar/export.ics` | v1 | 扩展功能（2026-09-22） | 导出日历 ICS 文件 |
| POST | `/api/v1/calldata/decode` | v1 | 扩展功能（2026-09-22） | 交易 calldata 解码（4byte 目录匹配） |
| GET | `/api/v1/daily-briefing/today` | v1 | 扩展功能（2026-09-22） | 今日 Alpha 简报（定时任务产出） |
| GET | `/api/v1/dashboard/daily-flash` | v1 | 扩展功能（2026-09-22） | Dashboard 每日快讯聚合 |
| POST | `/api/v1/diagnostic/wallet` | v1 | 扩展功能（2026-09-22） | 钱包体检诊断（实网 RPC 查询） |
| POST | `/api/v1/identity/evaluate` | v1 | 扩展功能（2026-09-22） | 身份 stamping 评估 |
| GET | `/api/v1/identity/stamping-guide` | v1 | 扩展功能（2026-09-22） | 身份 stamping 攻略 |
| POST | `/api/v1/il-sentinel/calculate-il` | v1 | 扩展功能（2026-09-22） | 无常损失计算（数学模型） |
| POST | `/api/v1/il-sentinel/check-lending-health` | v1 | 扩展功能（2026-09-22） | 借贷健康度检查（实网查询） |
| POST | `/api/v1/lineage/detect` | v1 | 扩展功能（2026-09-22） | 女巫资金谱系检测（仅分析用户声明的关联） |
| POST | `/api/v1/mev-rpc/benchmark` | v1 | 扩展功能（2026-09-22） | MEV RPC 延迟基准测试（实网探测） |
| GET | `/api/v1/mev-rpc/nodes` | v1 | 扩展功能（2026-09-22） | MEV RPC 节点列表 |
| POST | `/api/v1/onchain/sybil-check` | v1 | 扩展功能（2026-09-22） | 链上女巫行为检查（实网查询） |
| GET | `/api/v1/onchain/sybil-topology` | v1 | 扩展功能（2026-09-22） | 链上女巫拓扑分析（实网查询） |
| POST | `/api/v1/participation/tasks/auto-check` | v1 | 扩展功能（2026-09-22） | 参与任务自动核验（实网查询） |
| GET | `/api/v1/paymaster/active-sponsorships` | v1 | 扩展功能（2026-09-22） | 活跃 Paymaster 赞助列表（标注 simulated） |
| POST | `/api/v1/paymaster/simulate-gasless-tx` | v1 | 扩展功能（2026-09-22） | 无 Gas 交易模拟（标注 simulated） |
| GET | `/api/v1/playbook/templates` | v1 | 扩展功能（2026-09-22） | 参与剧本模板列表 |
| POST | `/api/v1/playbook/validate-and-generate` | v1 | 扩展功能（2026-09-22） | 校验并生成参与剧本 |
| GET | `/api/v1/pnl/summary` | v1 | 扩展功能（2026-09-22） | PnL 收益汇总（演示口径，标注 simulated） |
| POST | `/api/v1/pnl/records` | v1 | 扩展功能（2026-09-22） | 录入空投到账记录（SQLite 持久化） |
| POST | `/api/v1/points/estimate` | v1 | 扩展功能（2026-09-22） | 积分估值估算（公式口径标注） |
| GET | `/api/v1/points/supported-protocols` | v1 | 扩展功能（2026-09-22） | 支持积分估值的协议列表 |
| GET | `/api/v1/projects/compare` | v1 | 扩展功能（2026-09-22） | 多项目对比 |
| GET | `/api/v1/projects/personas` | v1 | 扩展功能（2026-09-22） | 用户角色画像预设 |
| POST | `/api/v1/roi/simulate/portfolio` | v1 | 扩展功能（2026-09-22） | 组合级 ROI 模拟（公式口径标注） |
| GET | `/api/v1/roi/simulate/{project_id}` | v1 | 扩展功能（2026-09-22） | 单项目 ROI 模拟（公式口径标注） |
| POST | `/api/v1/scripts/generate` | v1 | 扩展功能（2026-09-22） | 生成参与脚本（模板渲染） |
| POST | `/api/v1/security/approvals` | v1 | 扩展功能（2026-09-22） | 安全审批列表 / 新建审批 |
| POST | `/api/v1/security/domain-check` | v1 | 扩展功能（2026-09-22） | 钓鱼域名检查（本地规则） |
| POST | `/api/v1/security/poison-tokens` | v1 | 扩展功能（2026-09-22） | 假币（poison token）检查（本地规则） |
| POST | `/api/v1/sell-off/simulate` | v1 | 扩展功能（2026-09-22） | 抛压模拟（公式口径标注） |
| GET | `/api/v1/smart-money/feed` | v1 | 扩展功能（2026-09-22） | 聪明钱动态流（诚实口径：无数据源时返回空列表，标注 simulated） |
| POST | `/api/v1/sybil/generate-dossier` | v1 | 扩展功能（2026-09-22） | 防女巫申诉存证报告生成（实网 RPC 探测 + 模板渲染，无 LLM） |
| POST | `/api/v1/team-studio/assign-task` | v1 | 扩展功能（2026-09-22） | 多操作员任务分配（内存态，重启即失） |
| GET | `/api/v1/team-studio/dashboard` | v1 | 扩展功能（2026-09-22） | 多操作员看板（内存态，重启即失） |
| POST | `/api/v1/team-studio/operator` | v1 | 扩展功能（2026-09-22） | 录入 / 更新操作员（内存态，重启即失） |
| GET | `/api/v1/unlocks/schedule` | v1 | 扩展功能（2026-09-22） | 代币解锁时间表（真实 DefiLlama 数据） |
| GET | `/api/v1/unlocks/project/{project_id}` | v1 | 扩展功能（2026-09-22） | 单项目解锁详情（真实 DefiLlama 数据） |
| GET | `/api/v1/watched-wallets/{wallet_id}/activity` | v1 | 扩展功能（2026-09-22） | 监控钱包动态（实网查询） |
| GET | `/api/v1/whale-mirror/benchmarks` | v1 | 扩展功能（2026-09-22） | 跟单基准列表（标注 simulated） |
| POST | `/api/v1/whale-mirror/compare` | v1 | 扩展功能（2026-09-22） | 跟单对比分析（标注 simulated） |
| GET | `/api/v1/project-identity/aliases` | v1 | V3（已实现，2026-11-09） | 项目身份别名列表（§54） |
| POST | `/api/v1/project-identity/aliases` | v1 | V3（已实现，2026-11-09） | 新增/覆盖手工别名（管理员） |
| DELETE | `/api/v1/project-identity/aliases/{alias_id}` | v1 | V3（已实现，2026-11-09） | 删除别名（管理员） |
| POST | `/api/v1/project-identity/resolve` | v1 | V3（已实现，2026-11-09） | 调试：查看名称/赛道解析到哪个 project_id |
| POST | `/api/v1/project-identity/aliases/backfill` | v1 | V3（已实现，2026-11-09） | 存量 projects 行回填 backfill 别名（默认 dry-run，管理员） |
| GET | `/version` | — | MVP（已实现） | 版本与环境元信息（**无 `/api` 前缀**） |
| GET | `/health` | — | MVP（已实现） | 健康检查（基础设施 API） |
| GET | `/metrics` | — | MVP（已实现） | Prometheus 指标 |

### 3.1 曾被本文档列为「已实现」但实际不存在的端点

以下路径**当前没有任何路由**（实测状态码见括号）。本节保留它们只为提示
「文档曾经这么写过」，不要再按旧文档去调用：

| 方法 | 旧文档写的路径 | 实测 | 真相 |
| --- | --- | --- | --- |
| GET | `/api/v1/project/{id}` | 404 | 路径是**复数** `/api/v1/projects/{id}` |
| POST | `/api/v1/re-score/{id}` | 404 | 从未实现；重算走 `POST /api/v1/run` |
| GET | `/api/v1/audit` | 404 | 从未实现 |
| GET | `/api/v1/collections/logs` | 405 | 从未实现（405 因路径撞上 `PATCH /collections/{source_id}`） |
| POST | `/api/v1/collections/trigger/{source_id}` | 404 | 参数与动词顺序相反：`POST /collections/{source_id}/trigger` |
| GET | `/api/v1/discoveries/{id}` | 404 | 从未实现，只有列表端点 |
| GET | `/api/v1/discoveries/stats` | 404 | 从未实现；概览走 `/dashboard/overview` |
| GET | `/api/v1/feedback` | 405 | 列表端点不存在；按项目查是 `GET /feedback/{project_id}` |
| GET | `/api/v1/participation-tasks` | 404 | 挂在项目下：`/projects/{project_id}/participation-tasks` |
| GET | `/api/v1/webhook/status` | 404 | 真实路径含 provider：`/webhook/alchemy/status` |
| POST | `/api/v1/projects/{id}/ai-brief/regenerate` | 404 | 强制重新生成用 `POST /ai-brief` + `{"force": true}`（2026-09-06 起） |
| GET / PATCH | `/api/v1/quarantine/{id}` | 404 | 解除隔离是 `POST /quarantine/release` |
| POST | `/api/v1/watchlist` | 405 | 项目 id 在路径上：`POST /watchlist/{project_id}` |
| PUT | `/api/v1/projects/{id}/funding` | 405 | 真实动词是 **PATCH** |
| GET | `/api/version` | 404 | 真实路径是 `/version` |
| GET | `/api/v1/archive` | 404 | 真实路径是 `/archive/runs` |

> 本表**刻意与 §3 采用同一套列布局**（方法列独立、路径单独放反引号里）。
> 这样「解析总览表时必须跳过 §3.1」才是一条真会生效的规则 ——
> `test_overview_parser_finds_rows_and_skips_phantom_table` 通过改小标题就能
> 验证它确实在起作用。
>
> 此前 §3.1 把方法和路径挤在同一个反引号单元格里，于是那段跳过逻辑
> **永远不会被触发**：一条永不执行的规则等于没有规则，而测试照样全绿。
> 这是靠变异验证（把 `### 3.1` 改成 `### 3.2`，预期变红却全绿）才暴露的。

> 所有业务端点当前均在 `/api/v1`（首个稳定版）。V2 发布后，该表将增加 `/api/v2/*` 行并标注 v1 为 Deprecated。详见 [ENGINEERING_ROADMAP.md §26](ENGINEERING_ROADMAP.md)。

---

## 4. POST /api/v1/run

触发一次完整评分分析。接收项目列表（不自动采集外部源），同步运行并行评分
Pipeline（Narrative / Team / Risk / Tokenomics 四个 Agent + Scorer 加权），
返回评分结果与三档分类。单次最多 **100** 个项目。

**请求体**
```json
{
  "projects": [
    {
      "name": "LayerX",
      "url": "https://layerx.xyz",
      "sector": "L2",
      "stage": "testnet",
      "has_testnet": true,
      "has_points_program": true,
      "no_token_yet": true,
      "recent_funding": true
    }
  ],
  "enable_llm": false,
  "llm_model": "gpt-4o-mini"
}
```

字段说明（实测自 OpenAPI schema）：

- `projects`（**可选**，最多 100 项）：待评分项目列表。
  **省略或传 `null` 时不报错** —— 服务端会转为「从 `raw_projects` 队列取待分析
  项目」的自动模式，这也是首页「一键跑一遍」按钮发 `{}` 空 body 的原因。
  想显式指定项目就必须传这个字段。
  - `name`（该项**必填**）：项目名称
  - `url` / `sector` / `stage`（可选）：官网、赛道、部署阶段
  - `has_testnet` / `has_points_program` / `no_token_yet` / `recent_funding`
    （可选 bool）：空投信号
- `enable_llm`（可选 bool，默认 `false`）：是否启用 LLM 增强
  （默认走规则引擎路径）
- `llm_model`（可选 string，默认 `gpt-4o-mini`）：LLM 模型名称
  （仅在 `enable_llm=true` 时生效）

**鉴权**：`/api/v1/run` 属于管理员前缀，匿名 token 会拿到 **403**。

**响应 200**
```json
{
  "ok": true,
  "data": {
    "run_id": "api-run-20240708-120000",
    "status": "completed",
    "project_count": 1,
    "scored_count": 1,
    "error_count": 0,
    "top_score": 85,
    "top_projects": [
      {
        "id": "layerx-001",
        "name": "LayerX",
        "sector": "L2",
        "stage": "testnet",
        "score": 85,
        "label": "FARM",
        "confidence": 1.0,
        "reason": ["strong airdrop signal", "early narrative", "credible team"]
      }
    ]
  }
}
```

> 注：`top_projects` 按分数排序返回前 10 个；`scored_count` 为成功评分数量；
> `error_count` 为 agent 执行失败的项目数。
>
> **评分阈值（实测自 `app/agents/scorer.py` 的 `LABEL_THRESHOLDS`）**：
> FARM ≥65 / WATCH ≥50 / IGNORE <50，权重版本 **v1.2**。
> 原文标注的「v1.1」已过期 —— 阈值数字没变，但版本号变了；
> `test_frontend_enum_parity.py` 会把前端展示的阈值与这张表钉在一起。

**错误**

- `422`：输入校验失败（项目数超过 100、`name` 缺失等，FastAPI 自动校验）
- `403`：用匿名 token 调用（本端点是管理员前缀）
- `500`：Pipeline 执行失败（body 的 `error.message` 带定位信息）
**cURL**
```bash
curl -X POST http://localhost:8002/api/v1/run \
  -H 'Content-Type: application/json' \
  -d '{"projects":[{"name":"LayerX","url":"https://layerx.xyz","sector":"L2","stage":"testnet","has_testnet":true,"has_points_program":true,"no_token_yet":true,"recent_funding":true}],"enable_llm":false}'
```

---

## 5. GET /api/v1/projects

> **本节已按实测重写（2026-08-22）**。原文的六个 query 参数里，
> **`search` / `limit` / `order` 三个根本不存在**，`label` / `sector` / `stage`
> 也**不支持逗号多选**（实测 `label=FARM,WATCH` 返回 `total: 0` —— 它被当成
> 一个字面值去精确匹配，既不报错也不匹配，是最难发现的那种错）。
> 响应也不是扁平数组，而是带分页元信息的对象。

**Query 参数**（实测，全部来自 OpenAPI schema）

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `page` | int ≥1 | `1` | 页码 |
| `page_size` | int 1–500 | **`20`** | 每页条数（超出范围 **422**） |
| `label` | string | - | **精确**匹配 `FARM`/`WATCH`/`IGNORE`，不支持多选 |
| `sector` | string | - | **精确**匹配赛道 |
| `stage` | string | - | **精确**匹配部署阶段 `ideation`/`testnet`/`mainnet` |
| `min_score` | int 0–100 | - | 分数下限 |
| `sort_by` | string | `score` | 排序字段 |
| `sort_order` | enum | `desc` | `asc`/`desc`（非法值 **422**） |
| `auto_discovered` | bool | - | 只看自动发现 / 只看手工录入 |
| `include_hidden` | bool | `false` | 是否包含被已发币复查隐藏的项目（2026-10-08，见下） |

**`include_hidden`（2026-10-08，ADR-015 补充）**：每日已发币复查
（`app/services/launch_review.py`）把**确认已发币**且没有积分计划 / 任务入口 /
明确空投措辞的项目写上 `hidden_reason = "already_launched_no_path"`，默认列表、
看板、日报、推送都不再出现它们，但**不删除**。传 `include_hidden=true` 时列表项
带 `hidden_reason` 字段（未隐藏为 `null`）。之后出现后续空投路径，下一轮复查自动恢复。
另有 `hidden_reason = "not_a_project"`：RootData 人物 / 机构 / 社媒条目被误当成项目入库，
由存量追溯脚本写入，复查不会撤销，只能人工恢复。
「确认已发币」要有正面证据（ticker / gecko_id / 上市源 / 已发币品牌，或 CoinGecko
全量币表严格命中），RootData 没给 token 字段且币表也对不上的项目算状态未知，不隐藏。

**`POST /api/v1/projects/{project_id}/unhide`（2026-10-08，管理员专用）**：人工恢复显示。
清掉 `hidden_reason` / `hidden_at` 并写 `unhidden_by_user_at`，之后每日复查不再自动
隐藏该项目。对未隐藏的项目调用同样返回 200（同样记下人工决定）；项目不存在返回 404。
响应体同 `GET /api/v1/projects/{id}`。详情接口也带这三个字段。

**没有 `search` 参数**：首页的关键词搜索是**前端在已取回的列表上过滤**的，
不是服务端搜索。这意味着搜索范围受当前分页限制 —— 这是现状，不是 bug，
但不要以为它在全库范围内搜索。

**响应 200**（实测形状，列表项为精简字段，不含四个分析块）
```json
{
  "ok": true,
  "data": {
    "projects": [
      {
        "id": "cf62d275-db05-5d8b-ad83-ec8de18cd3ce",
        "name": "Scroll zkEVM",
        "sector": "ZK",
        "stage": "mainnet",
        "score": 83,
        "label": "FARM",
        "confidence": 0.814,
        "discovery_source": "seed",
        "discovered_at": null,
        "auto_discovered": false
      }
    ],
    "total": 288,
    "page": 1,
    "page_size": 20,
    "filters": { "label": null, "sector": null, "stage": null, "min_score": null },
    "sort": { "by": "score", "order": "desc" }
  }
}
```

**错误行为（实测，与原文不同）**

- 非法 `sort_order` → **422**（原文写 400）
- 非法 `label`（如 `NOPE`）→ **200 + 空列表**，不报错。
  过滤值打错**不会**得到提示，只会「查不到东西」—— 排查时先怀疑枚举值拼写。
- `page_size` 越界 → **422**
---

## 6. GET /api/v1/projects/{id}

> **本节已按实测重写（2026-08-22）**。早期版本把路径写作
> `/api/v1/project/{id}`（**单数**，实测 404），并按数据库列名把四个分析块
> 写成顶层的 `narrative_json` / `team_json` / `risk_json` / `tokenomics_json`，
> 还凭空多了一个 `lineage` 对象。真实响应把项目包在 `data.project` 里，
> 四个块的键名去掉了 `_json` 后缀，字段名也与旧文档不同。
>
> **这份错文档是四个前端 bug 的源头**：详情页照着它读 `team.flags`、
> `team.risk_level`、`risk.farming_cost`、`tokenomics.unlock_pressure`，
> 四个键在真实响应里都不存在，于是那四格永远显示「无」或「—」。

**路径参数**：`id`（项目主键，uuid 字符串）

**响应 200**（实测形状，取自真实库中一条记录）
```json
{
  "ok": true,
  "data": {
    "project": {
      "id": "cf62d275-db05-5d8b-ad83-ec8de18cd3ce",
      "name": "Scroll zkEVM",
      "url": "https://scroll.io",
      "sector": "ZK",
      "stage": "mainnet",
      "score": 83,
      "label": "FARM",
      "confidence": 0.814,
      "reason": ["strong airdrop signal", "early narrative, high heat"],
      "sub_scores": { "narrative": 0.9, "team": 0.95 },
      "weight_version": "v1.2",
      "narrative":  { "sector": "ZK", "stage": "growth", "heat_score": 0.902, "timing": "early" },
      "team":       { "team_score": 0.95, "team_flags": ["tier-1 vc backed", "doxxed team"], "team_type": "doxxed", "risk_level": "low" },
      "risk":       { "token_risk": 0.267, "risk_flags": [], "unlock_pressure": "low", "sybil_difficulty": "high" },
      "tokenomics": { "vc_share": 0.35, "team_share": 0.2, "unlock_penalty": 0.35, "risk": 0.305 },
      "funding": { "funding_tier": "tier1" },
      "funding_note": null,
      "signals": [],
      "source": "defillama",
      "created_at": "2026-08-15 14:51:17",
      "updated_at": "2026-08-18 15:40:31"
    }
  }
}
```

### 6.1 容易读错的四个字段归属

| 界面上那格 | 正确的键 | 曾经读错成 | 读错的后果 |
| --- | --- | --- | --- |
| 团队 → Flags | `team.team_flags` | `team.flags` | 永远显示「无」，像是「这个项目没有风险标记」 |
| 团队 → 风险档位 | `team.risk_level` | 同名但后端原先没落库 | 永远空白 |
| 风险 → 交互成本 | `risk.farming_cost` | 同名但后端原先没落库 | 永远显示「—」 |
| 解锁压力 | `risk.unlock_pressure` | `tokenomics.unlock_pressure` | 该键只在 `risk` 块，代币经济那格永远「—」 |

**为什么读错键比报错更危险**：TypeScript 里读一个不存在的键不会抛错，
配上 `?? ''` 就静默变成「无」/「—」。「Flags：无」看起来像
**「这个项目干净」**，而不是「我读错了键名」—— 一个匿名团队的高风险项目，
会在页面上显示得像个没有任何问题的项目。

`test_frontend_field_parity.py` 现在把前端读的每个键与后端 Pydantic 模型的
`model_dump()` 对起来，读不存在的键会直接让 CI 变红。

### 6.2 历史行的补算策略：可重放才补

`risk_level` 与 `farming_cost` 是同一批修复加上的字段，但对**历史数据**
刻意处理得不一样：

- `risk_level` **补算**：它由 `team_score` 唯一决定，而 `team_score` 已落库，
  所以现算等于**重放同一个映射**，不是猜。
- `farming_cost` **不补**：它的输入 `has_points_program` 不在 `projects` 表里，
  无法忠实重放。历史行就是没有这个键，前端显示「—」。

**宁可显示「不知道」，也不端出一个看起来很像真值的默认值** ——
读者无法分辨「机器编的」和「原本就是这个值」。
参见 `tests/api/test_projects.py::TestLegacyRowBackfill`。

**错误**：`404` 项目不存在
```json
{ "ok": false, "data": null, "error": { "code": 404, "message": "project not found" } }
```

---

## 7. POST /api/v1/re-score/{id} — **未实现**

> **实测 404（2026-08-22）**。本节此前把它写成 MVP 端点，但全仓没有任何
> 对应路由。要重算某个项目，用 `POST /api/v1/run` 并在请求体里带上该项目
> —— pipeline 会重跑 analyze + score 并覆盖写库。
>
> 保留本节只为说明「旧文档承诺过这个路径」。不要照此实现调用方。
---

## 8. GET /api/v1/insights

**响应 200**
```json
{
  "ok": true,
  "data": {
    "total_projects": 23,
    "label_counts": { "FARM": 5, "WATCH": 12, "IGNORE": 6 },
    "sector_counts": { "L2": 8, "Restaking": 6, "DeFi": 9 },
    "hottest_narratives": [
      {
        "sector": "Restaking",
        "project_count": 6,
        "avg_heat_score": 0.82,
        "trend": "up"
      }
    ],
    "risky_teams": [
      {
        "id": "layerx-001",
        "name": "LayerX",
        "sector": "L2",
        "risk_level": "medium",
        "team_score": 0.35,
        "flags": ["previous failed project"]
      }
    ]
  }
}
```

> 全部从 `projects` 表聚合得出。
>
> `risk_level` 由 `team_json.team_score` 推导，真值是
> `app/agents/team.py::score_to_risk_level`：**<0.4 → high，0.4–0.7 → medium，
> >0.7 → low**。这个映射曾在三处各写一份（本端点、详情页、AI 简报），
> 现已统一收敛到那个函数 —— **同一个推导出现在 N 个地方，其中 N−1 个是待爆的 bug**。
>
> `trend` 由 `avg_heat_score` 推导。
>
> 实测当前 `risky_teams` 返回 **270 条**（288 个项目里绝大多数团队分不高），
> 每条含 `flags` / `id` / `name` / `risk_level` / `sector` / `team_score`。
---

## 8a. GET /api/v1/dashboard/overview

聚合「今日流水线」真实数据：采集运行统计、今日新增项目、发现队列待处理数、影子引擎评估数。供 Dashboard「今日流水线」卡片展示。

**响应 200**
```json
{
  "ok": true,
  "data": {
    "today": {
      "collection_runs": { "total": 5, "success": 4, "failed": 1 },
      "new_projects": 8,
      "new_farm_projects": 2
    },
    "discovery": {
      "pending_count": 12,
      "today_new": 6,
      "total": 180
    },
    "shadow": {
      "saved_today": 3,
      "label_counts": { "FARM": 1, "WATCH": 2, "IGNORE": 0 }
    }
  }
}
```

> `today.collection_runs` 统计今日 `collection_logs`；`discovery` 统计 `raw_projects`（待处理 = `processed=0`）；`shadow` 统计今日 `opportunity_assessments`。「今日」按 UTC 零点窗口计算。

---

## 8b. GET /api/v1/notifications

聚合通知中心真实数据：今日新建 FARM/WATCH、评分变化、采集失败告警，并合并当前用户已读状态。

**响应 200**
```json
{
  "ok": true,
  "data": {
    "unread_count": 3,
    "items": [
      {
        "id": "new-xxxx",
        "type": "new_project",
        "title": "今日新进 FARM：Nova Protocol",
        "tag": "FARM",
        "text": "主评分 82 · L2 · 建议参与",
        "project_id": "xxxx",
        "created_at": "2026-07-26 08:00:00",
        "read": false,
        "link": { "label": "查看项目", "href": "/project/xxxx" }
      },
      {
        "id": "score-xxxx-12",
        "type": "score",
        "title": "Nova Protocol 评分上升 8",
        "tag": "评分变化",
        "text": "评分 74 → 82 · 当前标签 FARM",
        "project_id": "xxxx",
        "created_at": "2026-07-26 07:45:00",
        "read": false,
        "link": { "label": "查看项目", "href": "/project/xxxx" }
      },
      {
        "id": "col-defillama-...",
        "type": "collector",
        "title": "defillama 采集器失败",
        "tag": "采集器告警",
        "text": "状态 failed：401 unauthorized",
        "created_at": "2026-07-26 07:30:00",
        "read": true,
        "link": { "label": "运维台", "href": "/ops" }
      }
    ]
  }
}
```

> - `new_project`：今日 `projects`（label ∈ FARM/WATCH）
> - `score`：`project_history` 同项目最新两条 score/label 有差异，且最新条在今日窗口
> - `collector`：今日 `collection_logs` 中 status ∈ failed/error
> - `read`：来自 `notification_reads`（按当前鉴权 user_id）

---

## 8c. POST /api/v1/notifications/read

标记通知已读并持久化。

**请求**
```json
{ "ids": ["new-xxxx", "score-yyyy-12"] }
```
或
```json
{ "all": true }
```

**响应 200**
```json
{
  "ok": true,
  "data": { "marked": 2, "ids": ["new-xxxx", "score-yyyy-12"] }
}
```

> `all=true` 时会对当前可聚合出的全部通知 id 写入已读；与 `ids` 可同时使用（并集）。按 `user_id` 隔离。

---

## 9. POST /api/v1/feedback

提交用户对项目的反馈（显式反馈回流）。

**请求体**（字段与上限均实测自 OpenAPI schema）
```json
{
  "project_id": "cf62d275-db05-5d8b-ad83-ec8de18cd3ce",
  "user_id": "default",
  "signal": "useful",
  "note": "该项目确实有空投，已参与",
  "outcome": "airdropped"
}
```

| 字段 | 必填 | 取值 / 上限 |
| --- | --- | --- |
| `project_id` | ✅ | string，≤64 字符 |
| `signal` | ✅ | `useful` / `useless` / `wrong_label` / `correct_outcome` |
| `user_id` | — | string，≤64 字符 |
| `note` | — | string，**≤2000** 字符（原文写 500，已更正） |
| `outcome` | — | `airdropped` / `not_airdropped` / `pumped` / `dumped` |

**响应 200**
```json
{
  "ok": true,
  "data": { "id": 1, "project_id": "uuid", "signal": "useful", "outcome": "airdropped", "created_at": "2026-07-08 08:00:12" }
}
```

**错误**：`422` 非法 signal/outcome 枚举或超长 note（FastAPI 校验，
**不是 400** —— 原文写错）；`404` 项目不存在。

> 权重校准有两类输入：`feedback` 提供主观四档与结果监督，`roi_outcomes` 提供真实产出
> （`airdrop_received` → 正样本、`airdrop_missed` → 负样本）。校准门禁为
> **≥200 条 live 样本且其中 ≥30 条 FARM 相关**，`backtest`（历史回测）样本不计入；
> 未达门槛时 `/calibration/status` 会明确回「样本不足」而不是给一个不可信的调整建议。
> 实测（2026-10-30）：live 3 / FARM 2、backtest 50 —— 复盘页进度条是真实值，不是加载失败。

---

## 10. GET /api/v1/feedback/{project_id}

> **本节已按实测重写（2026-08-22）**。原文写的是 `GET /api/v1/feedback`
> 带一堆 query 过滤参数（`signal` / `outcome` / `limit`）—— 那个端点**不存在**
> （实测 405），过滤参数也全是虚构的。真实接口是**按项目查汇总**，
> 唯一参数是路径里的 `project_id`。

查询某个项目的反馈汇总（供详情页与复盘页展示）。

**路径参数**：`project_id`

**响应 200**（实测形状）
```json
{
  "ok": true,
  "data": {
    "project_id": "cf62d275-db05-5d8b-ad83-ec8de18cd3ce",
    "count": 0,
    "signals": {},
    "items": []
  }
}
```

- `count`：该项目的反馈总条数
- `signals`：按 signal 取值聚合的计数（如 `{"useful": 3, "wrong_label": 1}`）
- `items`：明细列表

**行级数据隔离（V3，W12-10）**：
- 非管理员（`analyst` / `viewer` / `anonymous`）：仅能查看属于自身的反馈记录与统计计数，无法查看他人数据。
- 管理员（`admin`）：可查看所有用户的反馈，亦可通过 `?user_id=` 过滤特定用户。

### 10.1 GET /api/v1/feedback/pending-review

待复盘队列。参数：`limit`（默认 **20**）、`user_id`（可选）。
返回 `data.items[]`，每项含 `project_id` / `name` / `sector` / `stage` /
`score` / `label` / `confidence` / `url` / `updated_at` / `has_interaction` 等。

### 10.2 POST /api/v1/feedback/batch

批量提交反馈，单次上限 **50** 条（前端 `BATCH_LIMIT` 由
`test_frontend_enum_parity.py` 钉住与后端一致）。

同一批结果同时写入收益台账 `roi_outcomes`（`source='manual'`）：
`outcome=airdropped` → `airdrop_received`，`not_airdropped` → `airdrop_missed`；
`dumped` 只是项目失败，不代表空投产出，**不写台账**。同一 `(user, project)`
只保留一条人工空投产出行（重复标记同一结果不新增，改了结果则更新该行）。
响应里的 `roi_outcomes_written` 是本批实际写入/更新的台账行数。

### 10.3 GET /api/v1/calibration/status

权重校准状态。**反馈条数不等于有效样本数**：`total_feedback` 是 feedback 表行数，
`gate` 才走校准引擎的真实提取口径（同项目去重、要求项目 `sub_scores` 八维齐全）。

| 字段 | 说明 |
| --- | --- |
| `gate.live_samples` | 计入 live 桶的有效样本（权威门禁计数） |
| `gate.farm_samples` | 其中真实标签为 FARM 的样本（门槛 30） |
| `gate.min_live_samples` / `gate.min_farm_samples` | 200 / 30，阈值由 WEIGHT_CALIBRATION §3.3 规定，接口不修改 |
| `gate.samples_needed` / `gate.farm_samples_needed` | 还差多少条才达门禁 |
| `gate.total_by_source` | `live` / `backtest` 分桶计数；回测样本**不计入**门禁 |
| `roi_ledger.event_counts` | 收益台账各事件条数（`airdrop_received` / `airdrop_missed` 等） |
| `roi_ledger.manual_signal_samples` | 人工录入（live）的到账/未领样本数 |
| `roi_ledger.signal_samples_by_source` | 按 `live` / `backtest` 分桶的正负样本数；历史回溯补录记为 backtest |

旧字段 `calibration_ready` / `samples_needed` 仍按反馈条数计算，保持历史接口契约；
判断「能否启动校准」应以 `gate.passed` 为准。

---

## 11. GET /api/v1/audit — **未实现**

> **实测 404（2026-08-22）**。全仓没有 audit 路由，本节描述的查询参数与响应
> 结构都是设计稿，不是现状。审计能力当前只体现为结构化日志
> （`LOG_FORMAT=json`），没有查询接口。
>
> 保留本节只为记录设计意图；实现前不要按它写调用方。原文中的 `re-score`
> 过滤值同样指向一个不存在的动作。

---

## 12. GET /health

**响应 200**
```json
{ "ok": true, "data": { "status": "healthy", "db": "connected", "projects": 23, "config_version": "1.0.0" } }
```

---

## 13. POST /api/v1/events

提交隐式行为埋点。前端在 Dashboard 交互时调用，用于后续反馈校准与个性化排序。

**请求体**（实测：`detail` 是**字符串**，不是 JSON 对象）
```json
{
  "project_id": "cf62d275-db05-5d8b-ad83-ec8de18cd3ce",
  "user_id": "default",
  "event_type": "expand",
  "detail": "{\"duration_ms\":1200,\"section\":\"reason\"}"
}
```

| 字段 | 必填 | 取值 / 上限 |
| --- | --- | --- |
| `event_type` | ✅ | string，≤32 字符（**无枚举约束**，任意字符串都收） |
| `project_id` | — | string，≤64；全局事件（如 `page_view`）可省略 |
| `user_id` | — | string，≤64 |
| `detail` | — | **string**，≤4000 字符；要放结构化内容需自行 JSON 序列化 |

> 原文把 `detail` 写成 JSON 对象、并声称 `event_type` 限定
> `click|expand|feedback|filter_change|page_view` —— 两者都不对：
> 传对象会 422，传任意 `event_type` 反而会被接受。
> **一个不校验的枚举，读文档的人却以为它在校验** —— 埋点名打错不会有人拦，
> 只会在后续统计里多出一个孤立的事件名。

**响应 200**
```json
{ "ok": true, "data": { "id": 1, "event_type": "expand", "created_at": "2026-07-08 08:00:12" } }
```

**错误**：`422` 超长字段或 `detail` 传了非字符串。

---

### 13b. GET /api/v1/events

查询隐式行为事件埋点列表（V3，W12-10 行级数据隔离）。

**查询参数**：
- `project_id`（可选，string）：按项目 ID 筛选
- `event_type`（可选，string）：按事件类型筛选
- `limit`（可选，int，默认 50，1~200）：返回条数
- `offset`（可选，int，默认 0）：分页偏移
- `user_id`（可选，string）：指定用户过滤（**仅管理员可用**；非管理员指定该参数无效，强制仅能查看自身事件）

**隔离规则**：
- 非管理员（`analyst`, `viewer`, `anonymous`）：仅能查看属于当前登录/Token 用户的行为事件埋点，无法查看他人事件。
- 管理员（`admin`）：默认可查看全量用户的事件埋点；可传入 `user_id` 过滤特定用户的事件。

**响应 200**
```json
{
  "ok": true,
  "data": {
    "items": [
      {
        "id": 1,
        "project_id": "layerx-001",
        "user_id": "usr_abc123",
        "event_type": "expand",
        "detail": "{\"duration_ms\":1200}",
        "timestamp": "2026-09-19 14:30:00"
      }
    ],
    "total": 1,
    "limit": 50,
    "offset": 0
  }
}
```

---

## 14. POST /api/v1/auth/anonymous

签发匿名 token。前端首次访问时调用，本端点自身**无需鉴权**（在公开路径里）。

**请求体**：`{}`（无任何字段。`user_id` 一律由服务端生成为 `anon-<uuid>`
—— 本端点在公开路径里，接受调用方自报身份等于允许冒用他人身份，
2026-08-30 起请求体里带的 `user_id` 会被静默忽略，不再是 schema 字段）

**响应 200**（实测形状 —— 注意**没有** `data` 包络）
```json
{
  "access_token": "eyJ1c2VyX2lkIjoiYW5vbi0wN2Zk...",
  "token_type": "Bearer",
  "expires_in": 259200,
  "user_id": "anon-07fd20436aa9"
}
```

> 它不走 `{ok, data}` 包络 —— 直接返回顶层 token 对象，因为要贴合 OAuth2 惯例。
> 前端的 `apiFetch` 会自动解包 `data`，所以这个端点必须单独处理，不能套用统一封装。
>
> ⚠️ 2026-10-08 更正：它**不是**唯一不包 `data` 的端点。`/pnl/summary`、`/smart-money/feed`、
> `/sell-off/simulate`、`/diagnostic/wallet`、`/daily-briefing/today`、`/gas/summary`、
> `/bot/*`、`/scripts/generate`、`/projects/compare` 等扩展端点把字段平铺在顶层；
> 另有不少端点把 `data_quality` / `count` 放在信封上。前端读这些要用 `apiFetchEnvelope`
> （返回完整响应体），用 `apiFetch` 会拿到 `undefined`。
>
> 字段名是 `access_token`（不是原文的 `token`），有效期是
> `expires_in` **秒数**（实测 259200 = **3 天**，不是原文说的「30 天」），
> 不是 `expires_at` 时间戳。`user_id` 形如 `anon-<hex>`（连字符，不是下划线）。
---

## 15. GET /version

> **本节已按实测重写（2026-08-22）**。原文写的路径是 `/api/version`
> —— 实测 **404**；真实路径是 `/version`（无 `/api` 前缀，与 `/health`
> `/metrics` 同属基础设施端点）。响应体也完全不同：原文列的
> `current_version` / `latest_version` / `deprecated_versions` /
> `sunset_versions` / `stable_versions` / `docs_url` **六个字段无一存在**。

版本与运行环境元信息。

**响应 200**（实测形状）
```json
{
  "ok": true,
  "data": {
    "version": "0.1.0",
    "app_env": "development",
    "llm_enabled": false
  }
}
```

> 版本弃用/下架清单当前**没有**接口承载 —— 原文那套字段是 API 版本治理的
> 设计稿。真要做版本迁移提示，需要先实现它，不能假设现在读得到。

---

## 16. GET /api/v1/discoveries

> **本节已按实测重写（2026-08-22）**。原文列的 7 个查询参数里
> **只有 3 个真实存在**（`min_score` / `page` / `page_size`），另外
> `source` / `auto_discovered` / `label` / `since` 全是虚构。
> 更糟的是：**传这些不存在的参数不会报错** —— FastAPI 静默忽略未声明的
> query 参数，实测 `?source=defillama&label=FARM&since=2026-01-01` 依然返回
> 全部 693 条。调用方会以为筛选生效了，拿到的却是未过滤的全量数据。

查询自动发现的原始项目队列（`raw_projects`）。

**鉴权**：普通身份即可（匿名 token 也能读）。

**查询参数**（实测自 OpenAPI schema）

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `page` | int ≥1 | `1` | 页码 |
| `page_size` | int 1–**200** | `20` | 每页条数（原文写 max 100，已更正） |
| `processed` | bool | - | `false` 只看未处理，`true` 只看已处理 |
| `min_score` | number ≥0 | `0.0` | `discovery_score` 下限 |

**响应 200**（实测形状）

```json
{
  "ok": true,
  "data": {
    "items": [
      {
        "raw_id": "796723d44e71486c8e75d55b710fa389",
        "source_id": "defillama",
        "dedup_key": "veda::Onchain Capital Allocator",
        "project_id": "5d84e1c8-6663-511d-9dbf-a24bdfbcb38e",
        "name": "Veda",
        "sector": "Onchain Capital Allocator",
        "stage": "mainnet",
        "discovery_score": 1.0,
        "processed": true,
        "discovered_at": "2026-08-15T14:51:16.956923+00:00",
        "score": 66,
        "label": "FARM",
        "confidence": 0.721
      }
    ],
    "total": 693,
    "page": 1,
    "page_size": 20
  },
  "error": null
}
```

字段名与原文的差异（都已按实测更正）：来源字段是 `source_id` 而非
`discovery_source`，另有 `raw_id` / `dedup_key` / `processed` 三个原文没提的
字段，而原文写的 `signal_count` / `auto_discovered` **不存在**。

---

## 17. GET /api/v1/discoveries/{id} — **未实现**

> **实测 404（2026-08-22）**。只有列表端点 `GET /api/v1/discoveries`，
> 没有单条详情端点。下面的响应示例是设计稿，不代表现状。
>
> 需要单条原始发现数据时，当前只能从列表结果里取，或直查 `raw_projects` 表。

<details>
<summary>原设计稿（未实现，仅存档）</summary>

```json
{
  "ok": true,
  "data": {
    "project": { "id": "uuid", "name": "LayerX" },
    "discovery": {
      "raw_id": "uuid",
      "source_id": "defillama",
      "dedup_key": "layerx::l2",
      "raw_data": { "tvl": 5000000, "has_token": false },
      "discovered_at": "2026-07-09 08:15:00",
      "discovery_score": 0.78
    },
    "signals": [
      {
        "signal_type": "tvl",
        "signal_source": "defillama",
        "signal_data": { "tvl": 5000000 },
        "signal_strength": 0.5,
        "captured_at": "2026-07-09 08:15:00"
      }
    ]
  },
  "error": null
}
```

</details>

---

## 18. GET /api/v1/discoveries/stats — **未实现**

> **实测 404（2026-08-22）**。Dashboard 概览走的是
> `GET /api/v1/dashboard/overview`，不是本节描述的这个端点。
> 下面的数字（`total_discovered: 156`、`by_source` 里的 `twitter` / `chain`）
> 全是虚构示例 —— 实测 `raw_projects` 共 693 条，来源只有
> coingecko / cryptorank / defillama / github / etherscan 五个。

<details>
<summary>原设计稿（未实现，仅存档）</summary>

```json
{
  "ok": true,
  "data": {
    "total_discovered": 156,
    "by_source": { "defillama": 89, "github": 32 },
    "by_label": { "FARM": 12, "WATCH": 45, "IGNORE": 99 },
    "daily_trend": [{ "date": "2026-07-03", "count": 22 }],
    "avg_discovery_score": 0.42
  },
  "error": null
}
```

</details>

---

## 19. GET /api/v1/collections/sources

> **本节已按实测重写（2026-08-22）**。原文把 `data` 写成一个**扁平数组**，
> 且每项字段（`enabled` / `sync_status` / `last_sync` / `api_calls_today`）
> 直接躺在顶层。真实形状是 `data.sources[]`，且状态字段全部**嵌在
> `status` 子对象里** —— 按旧文档写的调用方会读到一堆 `undefined`。
> 前端 `discoveries/page.tsx` 正是消费这个端点（由
> `test_frontend_enum_parity.py::TestNoHardcodedSourceList` 钉住）。

查询所有数据源的当前状态、最近同步信息与采集源评分卡。返回注册表中的全部源（当前 17 个），
包括 `defillama` / `github` / `github_curated` / `coingecko` / `medium` / `mirror` /
`telegram` / `farcaster` 以及需要凭据的付费源。

**响应 200**（实测形状）

```json
{
  "ok": true,
  "data": {
    "sources": [
      {
        "source_id": "defillama",
        "source_name": "DefiLlama",
        "source_type": "api",
        "config_ready": true,
        "operator_enabled": true,
        "is_enabled": true,
        "status": {
          "enabled": true,
          "sync_status": "success",
          "last_sync": "2026-08-15 14:51:17",
          "api_calls_today": 0
        },
        "scorecard": {
          "total_raw": 236,
          "analyzed": 236,
          "pending": 0,
          "quarantined": 0,
          "high_signal": 210,
          "avg_discovery_score": 0.76,
          "analysis_rate": 1.0,
          "quarantine_rate": 0.0,
          "last_discovered_at": "2026-08-15 14:48:02",
          "last_sync": "2026-08-15 14:51:17",
          "freshness_hours": 1.2,
          "verdict": "healthy",
          "recommendation": "产出稳定，可保持当前调度"
        }
      }
    ]
  },
  "error": null
}
```

三个 enabled 语义**刻意分开**，不要合并理解：

| 字段 | 含义 |
| --- | --- |
| `config_ready` | 该源所需的配置（如 API key）是否齐备 |
| `operator_enabled` | 运维是否手动开启（`PATCH /collections/{source_id}` 改这个） |
| `is_enabled` | 两者都成立才为 `true`，即**实际会不会跑** |

`scorecard` 由 `raw_projects` 与 `data_sources` 实时聚合，不含估算：`total_raw` / `analyzed` / `pending` / `quarantined` / `high_signal` 为计数，`avg_discovery_score` 为平均发现分，`analysis_rate` / `quarantine_rate` 为比率，`freshness_hours` 为距上次同步的小时数；`verdict` 取值 `healthy` / `noisy` / `low_signal` / `stale` / `failing` / `idle` / `no_data`，`recommendation` 为对应处理建议。

---

## 20. GET /api/v1/collections/logs — **未实现**

> **实测 405（2026-08-22）**。没有这个端点；405 是因为 `/collections/logs`
> 恰好匹配上 `PATCH /api/v1/collections/{source_id}` 的路径模式，
> FastAPI 于是回「方法不允许」而不是 404 —— 这个假信号本身就容易骗人：
> 405 看起来像「端点在、只是动词错了」。
>
> 采集日志当前只在 `collection_logs` 表里（实测 20 条），无查询接口。

---

## 21. POST /api/v1/collections/{source_id}/trigger

> **路径已按实测更正（2026-08-22）**。原文写的是
> `/collections/trigger/{source_id}`（动词在前）—— 实测 404。
> 真实路径把参数放在前面：`/collections/{source_id}/trigger`。

**鉴权（实测）**：无凭据 **401**；**匿名 token 就能触发（200）** ——
本端点**不在**管理员前缀清单里。原文标的「需管理员权限」不成立。

> 这值得单独指出：一个会真的去打外部 API、真的往库里写数据的端点，
> 目前**匿名身份就能调**。这是现状记录，不是推荐配置 —— 上生产前
> 应当考虑把 `/api/v1/collections` 加入 `ADMIN_ONLY_PREFIXES`。

**请求（可选入参）**：
- Query 参数：`?auto_run=true` 或 `?auto_run=false`
- JSON 请求体：`{"auto_run": true}`
- 语义：是否在采集完成后自动触发评分流水线。未传（`null`）时默认遵循全局配置 `COLLECTION_AUTO_RUN_ENABLED`（默认 `false`）。

**响应 200**（实测 —— **不是 202**，也**没有** `task_id`）

原文把它写成「`202 Accepted` + 返回采集任务 id + 去 `/collections/logs` 查日志」，
三点全错：OpenAPI 只声明 `200` 与 `422`；采集是**同步跑完**才返回的，
所以没有任务 id 可给；而 `/collections/logs` 这个查日志端点本身不存在（见 §20）。

```json
{
  "ok": true,
  "data": {
    "source_id": "etherscan",
    "status": "success",
    "items_collected": 2,
    "items_new": 2,
    "items_duplicate": 0,
    "started_at": "2026-08-22T18:14:33.043194+00:00",
    "finished_at": "2026-08-22T18:14:37.209419+00:00",
    "auto_run": null,
    "auto_run_skipped": null
  },
  "error": null
}
```

> **这个端点会真的去打外部 API 并写库** —— 它同步执行完整采集，
> 把新条目写进 `raw_projects`。不要当成「排个队而已」拿去随手试。
> `auto_run` 为 `null` 表示没有连带触发分析（受
> `COLLECTION_AUTO_RUN_ENABLED` 或请求入参 `auto_run` 控制，默认 `false`；触发时返回分析排空结果字典）。
> 若因已有分析任务在飞而跳过排空，`auto_run_skipped` 将标记为 `"queue_drain_in_progress"`。

---

## 22. 数据模型（概要，详见 DATA_SCORING_DICT.md）

> **本节已按实测更正（2026-08-22）**。`ProjectRecord` 原来那串字段名是照
> **数据库列名**抄的，与 **API 响应**不是一回事 —— 详情页 bug 的根源就在这。
> 现在两者分开列。

**API 响应字段**（`GET /projects/{id}` → `data.project`，见 §6）：
`id, name, url, sector, stage, score, label, confidence, reason[], sub_scores,
weight_version, veto, narrative, team, risk, tokenomics, funding, funding_note,
signals, source, created_at, updated_at`

> `veto`（2026-09-01 新增，ADR-015）：资格门否决原因，取值
> `"already_launched"` / `"no_participation_path"` / `null`。
> **`score` 不因否决改变** —— 被否决的项目分数照样可以很高，所以只看
> `score` 与 `label` 无法区分「模型给了低分」和「被业务规则否决」。
> `null` 语义是「未经资格门评估」（该行在资格门上线前写入），不是
> 「通过了资格门」；重算需显式跑 `POST /run`。
> 人类可读的说明同时出现在 `reason[0]`，前端零改动即可显示。

**数据库列名**（`projects` 表，供直查 SQL 用）：
`narrative_json, team_json, risk_json, tokenomics_json` —— 带 `_json` 后缀的是
**列名**，API 响应里会去掉后缀。原文列的 `recommendation` / `lineage` /
`discovery_source` / `auto_discovered` / `signal_count` 不在详情响应里
（其中 `discovery_source` / `auto_discovered` 只出现在**列表**响应，见 §5）。

- `DiscoveryRecord`（`raw_projects` 表实测列）：
  `raw_id, source_id, dedup_key, raw_data, discovered_at, processed,
  processed_at, project_id, discovery_score, quarantined, quarantine_reason`
  —— 注意**没有 `name` 列**，项目名藏在 `raw_data` JSON 里。
- `SignalRecord`：`signal_id, project_id, signal_type, signal_source,
  signal_data, signal_strength, captured_at`
- `NarrativeResult` / `TeamResult` / `RiskResult` / `TokenomicsResult` /
  `ScoreResult`：见各 Agent 的输出字典（真值为
  `backend/app/models.py` 的 Pydantic 模型，
  `test_frontend_field_parity.py` 会把前端读的键与它们对起来）。

### 22.1 Opportunity v2.0 Shadow API

`opportunity-v2.0` 当前只以 Shadow 模式追加证据和不可变评估快照。`opportunity_shadow_enabled` 默认 `false`，仅控制评分 pipeline 是否自动旁路执行；以下显式 API 在开关关闭时仍可调用。Shadow 结果不会更新 `projects.score`、`projects.label` 或 `projects.recommendation`，现有 `score-v1.4` 标签仍是权威输出。

| 方法 | 路径 | 成功状态码 | 说明 |
| --- | --- | ---: | --- |
| `POST` | `/api/v1/projects/{project_id}/opportunity/evidence` | `201` | 追加一条带来源和验证状态的证据 |
| `GET` | `/api/v1/projects/{project_id}/opportunity/evidence` | `200` | 按时间倒序返回完整证据历史，包括 invalidated 记录 |
| `POST` | `/api/v1/projects/{project_id}/opportunity/evaluate` | `200` | 显式执行评估并追加不可变快照 |
| `GET` | `/api/v1/projects/{project_id}/opportunity` | `200` | 返回默认画像的最新快照及 `stale`、`review_due` |

追加证据示例：

```json
{
  "factor_key": "participation_open",
  "value": true,
  "value_type": "bool",
  "observation_type": "observed",
  "source_url": "https://project.example/rules",
  "source_type": "official_docs",
  "source_grade": "A",
  "observed_at": "2026-07-15T11:00:00Z",
  "verification_status": "verified",
  "independence_group": "official-rules"
}
```

评估响应同时包含内部 `status` 和公开 `public_label`。映射为：`ACTIONABLE → FARM`、`MONITOR/INSUFFICIENT_EVIDENCE → WATCH`、`NOT_FIT → IGNORE`；`BLOCKED` 表示必须先提供可信修复证据，不能因时间经过自动解除。稀疏 legacy 输入不会补中性默认值，而是返回 `INSUFFICIENT_EVIDENCE/WATCH`。完整响应还包含模型/画像版本、概率与经济区间、风险、置信度、原因码、证据 ID、复查和过期时间。

错误：四个端点在项目不存在时返回 `404 PROJECT_NOT_FOUND`；`POST evidence` 的未知因子、值类型不匹配、非法范围或额外字段返回统一 `422 VALIDATION_ERROR`。显式 evaluate 的意外服务/数据库错误按全局 `500` 处理。
---

## 23. 版本管理

> **本节已按实测更正（2026-08-22）**。原文说「版本元端点 `GET /api/version`
> 返回当前/最低/已弃用/已下架版本列表」—— 那个路径实测 404，真实端点是
> `GET /version`，返回的是 `version` / `app_env` / `llm_enabled` 三个字段，
> **没有任何版本清单**。下面把「已实现」和「设计意图」分开写。

**已实现**

- 当前 API 版本为 **v1**（稳定版），所有业务端点都在 `/api/v1` 下。
- `GET /version` 返回 `version` / `app_env` / `llm_enabled`。

**尚未实现（设计意图，实现前不要依赖）**

- 版本清单（当前 / 最低 / 已弃用 / 已下架）没有接口承载。
- 同一大版本内向后兼容（字段仅增不减、响应仅扩不缩）是约定而非机制，
  没有自动校验。
- 弃用期响应头（`Deprecation: true` / `Sunset` / `Link`）尚未实现。
- 版本策略与弃用流程详见 [ENGINEERING_ROADMAP.md §26](ENGINEERING_ROADMAP.md)。

---

## 24. 错误码表

| 状态码 | 含义 | 触发场景 |
| --- | --- | --- |
| 400 | Bad Request | 参数非法（枚举 / 类型错误） |
| 401 | Unauthorized | 缺失 / 错误的凭据 |
| 403 | Forbidden | 凭据有效但权限不足（匿名 token 访问管理员前缀） |
| 404 | Not Found | `id` 不存在，或路径本身不存在 |
| 405 | Method Not Allowed | 路径存在但动词不对 —— **也可能是路径压根不存在、只是恰好匹配上了另一个路由的模式**（例：`/collections/logs` 撞上 `PATCH /collections/{source_id}`） |
| 422 | Validation Error | Pydantic 校验失败（FastAPI 自动） |
| 500 | Internal Error | agent 执行异常 / DB 不可用 |

---

## 25. 速率限制

- 当前**不限制**（`APP_ENV=development`）。
- 设计意图：每 IP 60 req/min（超限返回 `429`），Dashboard 轮询与 cron 不受影响
  —— **尚未实现**，不要假设已有保护。

---

## 26. 示例：端到端最小流程

> 每条命令都按实测路由校对过（2026-08-22）。原版第 4 步用的是单数
> `/api/v1/project/{id}`、第 5 步调的 `/re-score/{id}` 根本不存在
> —— 照抄会直接拿到 404。

```bash
# 1) 启动服务（见 DEPLOYMENT.md）
python run.py &

# 2) 跑一次评分
curl -X POST http://localhost:8002/api/v1/run -H 'Content-Type: application/json' -d '{"projects":[{"name":"LayerX","sector":"L2","stage":"testnet","has_testnet":true,"has_points_program":true,"no_token_yet":true,"recent_funding":true}],"enable_llm":false}'

# 3) 看 Top 项目
curl 'http://localhost:8002/api/v1/projects?label=FARM&limit=10'

# 4) 看详情（复数 projects）
curl http://localhost:8002/api/v1/projects/a1b2c3d4-e5f6-5a7b-8c9d-0e1f2a3b4c5d

# 5) 重算：没有 re-score 端点，重新提交同一个项目走 /run 即可覆盖写库
curl -X POST http://localhost:8002/api/v1/run -H 'Content-Type: application/json' -d '{"projects":[{"name":"LayerX","sector":"L2","stage":"testnet"}],"enable_llm":false}'
```

---

## 27. interactions（参与记录）

### 27a. POST /api/v1/interactions

创建项目参与记录（用于校准与复盘）。

**请求体**:
```json
{
  "project_id": "uuid-here",
  "status": "active",
  "started_at": "2026-07-26",
  "cost_usd": 120.0,
  "profit_usd": null,
  "hours_spent": 6.5,
  "outcome": "pending",
  "activities": "Galxe 任务 + 测试网交互",
  "note": "多钱包参与"
}
```

**响应 201**:
```json
{
  "ok": true,
  "data": { "id": 1, "project_id": "uuid-here", "status": "active", "net_usd": -120.0 }
}
```

### 27b. GET /api/v1/interactions

列出参与记录（可按 project_id / status 筛选）。

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `project_id` | string | — | 按项目筛选 |
| `status` | string | — | planned/active/done/abandoned |
| `limit` | int | 50 | 1-200 |

**响应 200**:
```json
{
  "ok": true,
  "data": { "items": [...], "total": 34, "count": 5 }
}
```

### 27c. GET /api/v1/interactions/summary

聚合统计（校准矩阵 + 收益分析）。

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "total": 34,
    "by_status": { "planned": 6, "active": 3, "done": 21, "abandoned": 4 },
    "by_outcome": { "airdropped": 10, "not_airdropped": 5, "pending": 19 },
    "label_outcome_matrix": [
      { "label_at_start": "FARM", "outcome": "airdropped", "c": 8 }
    ],
    "total_cost_usd": 3250.0,
    "total_profit_usd": 15730.0,
    "net_usd": 12480.0,
    "total_hours": 186.0
  }
}
```

### 27d. GET /api/v1/projects/{project_id}/interactions

列出指定项目的全部参与记录（等价于 `GET /interactions?project_id=...`）。

### 27e. PATCH /api/v1/interactions/{interaction_id}

更新参与记录（状态流转 / 结果 / 成本收益）。

**请求体**（部分字段）:
```json
{
  "status": "done",
  "outcome": "airdropped",
  "profit_usd": 890.0
}
```

### 27f. DELETE /api/v1/interactions/{interaction_id}

删除参与记录。返回 `{ "ok": true, "data": { "deleted": true, "id": 1 } }`。

---

## 28. participation-tasks

### 28a. GET /api/v1/projects/{project_id}/participation-tasks

> **路径与响应已按实测更正（2026-08-22）**。原文写的是顶层
> `GET /api/v1/participation-tasks` 带 `project_id` **查询参数** —— 实测 404。
> 真实端点挂在项目下，项目 id 是**路径**的一部分。响应也不是扁平数组，
> 而是带 `summary` 聚合的对象。

查询某项目的参与任务清单（Galxe / Layer3 等平台任务）。

**路径参数**：`project_id`

**响应 200**（实测形状，节选）
```json
{
  "ok": true,
  "data": {
    "project_id": "cf62d275-db05-5d8b-ad83-ec8de18cd3ce",
    "project_name": "Scroll zkEVM",
    "label": "FARM",
    "stage": "mainnet",
    "summary": {
      "total": 10,
      "required_count": 2,
      "by_category": { "信息核实": 3, "记录与复盘": 2, "主网产品": 1 }
    }
  }
}
```

---

## 29. quarantine（隔离队列）

### 29a. GET /api/v1/quarantine

列出隔离队列（采集失败 / 数据异常的原始记录）。实测当前 **3 条**。

响应形状为 `data.count` + `data.items[]`，每项含
`raw_id` / `source_id` / `dedup_key` / `raw_data` 等。

### 29b. POST /api/v1/quarantine

把一条原始记录加入隔离。

### 29c. POST /api/v1/quarantine/release

> **本节已按实测更正（2026-08-22）**。原文写的是
> `GET /api/v1/quarantine/{id}`（查看详情）与 `PATCH /api/v1/quarantine/{id}`
> （更新状态）—— **两者实测均为 404**，从未实现。真实的解除隔离动作是
> 一个不带路径参数的 `POST /quarantine/release`。

解除隔离。

---

## 30. watchlist（用户关注列表）

### 30a. GET /api/v1/watchlist

列出当前用户的关注项目。

**响应 200**:
```json
{
  "ok": true,
  "data": [
    { "id": 1, "project_id": "uuid", "note": "高优先级", "created_at": "2026-07-26T08:00:00Z" }
  ]
}
```

### 30b. POST /api/v1/watchlist/{project_id}

> **路径与请求体已按实测更正（2026-08-22）**。原文写的是
> `POST /api/v1/watchlist`，项目 id 放在**请求体**里 —— 实测 **405**
> （该路径只有 GET）。真实端点把项目 id 放在**路径**上，请求体只接受
> `note` 与 `user_id` 两个可选字段，**没有** `project_id` 字段。

添加项目到关注列表。

**路径参数**：`project_id`

**请求体**（全部可选）
```json
{ "note": "值得关注", "user_id": "default" }
```

### 30c. DELETE /api/v1/watchlist/{project_id}

从关注列表移除项目。

> 关注列表响应形状为 `data.items[] / total / page / page_size / user_id`
> （分页对象，非扁平数组）。实测当前 0 条。

---

## 31. funding（融资信息）

### 31a. GET /api/v1/projects/{project_id}/funding

> **响应已按实测更正（2026-08-22）**。原文写成一个「融资轮次数组」
> （`round` / `amount_usd` / `date` / `investors`）—— 那些字段**都不存在**。
> 真实响应是**单个聚合对象**，字段名全部带 `funding_` 前缀。

查询项目融资信息。

**响应 200**（实测形状）
```json
{
  "ok": true,
  "data": {
    "project_id": "cf62d275-db05-5d8b-ad83-ec8de18cd3ce",
    "funding": {
      "funding_total_usd": 80000000.0,
      "funding_rounds": 2,
      "funding_last_date": "2025-10-01",
      "funding_investors": ["Polychain", "Sequoia", "Bain Capital"],
      "funding_lead_investors": ["Polychain"],
      "funding_tier": "tier1"
    }
  }
}
```

`funding_tier` 取值：`tier1` / `tier2` / `tier3` / `none` / `unknown`
（真值在 `app/services/funding.py`，前端 `tierZh` 已覆盖全集）。

### 31b. PATCH /api/v1/projects/{project_id}/funding

> **动词与请求体已按实测更正（2026-08-22）**。原文写的是 **PUT** ——
> 实测 405（该路径只支持 GET / PATCH）；请求体原文写的
> `funding` / `funding_note` 两个字段也**都不存在**。

人工修正融资信息（编辑后触发重评）。

**请求体**（全部可选，实测字段名）
```json
{
  "funding_total_usd": 5000000,
  "funding_rounds": 1,
  "funding_last_date": "2026-06-01",
  "funding_investors": ["a16z"],
  "funding_lead_investors": ["a16z"],
  "recent_funding": true,
  "note": "2026-06 Seed"
}
```

---

## 32. ai_brief（AI 简报）

### 32a. GET /api/v1/projects/{project_id}/ai-brief

**只读缓存**（2026-09-06 起）：返回项目的 AI 简报缓存（规则生成 / 可选 LLM 增强），
有新鲜缓存就返回（`cached: true`），没有或已过期返回空态（`cached: false` +
`stale` 标记）。**GET 永不触发生成、永不花 LLM 额度** —— 生成一律走 §32b 的 POST。

> ⚠️ **本节此前记录的响应体是虚构的**（2026-08-24 按实测更正）。
> 原文写的是 `{"brief": "...", "llm_available": false, "generated_at": "..."}`
> —— 真实响应里**没有 `brief` 也没有 `generated_at`** 这两个字段，
> 正文在 `display_text`，而且**根本没有生成时间字段**。
>
> 照原文写前端会拿到 `undefined`，然后大概率被渲染成空白而不是报错 ——
> **一个字段名写错的文档，产生的是空白页面，不是错误信息。**
>
> 2026-09-06 起本节语义再次变更：简报加了 meta 缓存，响应新增
> `cached` / `stale` / `generated_at` 三个字段，`generated_at` 这次是
> 真实存在的了；GET 从「POST 的别名（每次重新生成）」改为「只读缓存」。

**响应 200**（命中新鲜缓存）:
```json
{
  "ok": true,
  "data": {
    "project_id": "proj-001",
    "project_name": "Nova Protocol",
    "mode": "rule",
    "llm_available": false,
    "degraded_reason": "llm_disabled",
    "cached": true,
    "stale": false,
    "generated_at": "2026-09-06T08:30:00+00:00",
    "headline": "Nova Protocol 是一个 L2 扩容方案...",
    "summary": "...",
    "bullets": ["..."],
    "paragraphs": ["...", "..."],
    "display_text": "...",
    "label": "WATCH",
    "label_zh": "持续观察",
    "score": 55,
    "confidence": 0.5
  }
}
```

**响应 200**（无缓存 / 已过期 —— 同样是 200，前端按 `cached` 分支）:
```json
{
  "ok": true,
  "data": {
    "project_id": "proj-001",
    "project_name": "Nova Protocol",
    "llm_available": false,
    "cached": false,
    "stale": true
  }
}
```

**缓存与 `stale`**：缓存存于 `projects.meta.ai_brief`，新鲜度 =
`generated_at` 晚于/等于行的 `updated_at`。项目被重评、改融资、采集回写
—— 任何行更新都会推高 `updated_at`，缓存自动过期（`stale: true`），
过期解读**不会**返回，避免旧分数配新解读的误导。

**`mode` 与 `degraded_reason`**：`mode` 只有 `llm` / `rule` 两个值，
而回退到 `rule` 有四种原因，必须靠 `degraded_reason` 区分：

| `degraded_reason` | 含义 | 该怎么办 |
| --- | --- | --- |
| `null` | 没有降级（`mode` 为 `llm`） | — |
| `llm_disabled` | 没配 `OPENAI_API_KEY` 或开关关着 | 配密钥 |
| `budget_exceeded` | **当日 LLM 预算已用完** | UTC 零点自动恢复；要立即恢复就调大 `LLM_DAILY_BUDGET_USD` 并重启 |
| `ledger_unavailable` | 预算账本读不出来，按 fail-closed 停用 LLM | 查数据库可写性，**不是**预算配置问题 |
| `llm_error` | 所有接口都失败了 | 查 `llm.failed` 日志 / 接口可用性 |

> **Agent 路径同口径（2026-08-25 起）**：流水线 Agent 侧按拒绝原因分流成
> `llm.budget_refused`（info）与 `llm.ledger_fail_closed`（error，fail-closed
> 事故），不再与 `llm.failed` 混作一条 —— 判读详见 OPERATIONS §4.4。

> 这个字段是 2026-08-24 新增的。此前响应里只有 `mode`，
> 四种原因**完全无法区分**，前端只能对所有 `rule` 说同一句
> 「当前未配置大模型密钥」—— 在密钥已配好、只是预算耗尽时那句话是错的，
> 而且会把人引向完全错误的排查方向。
> **降级本身不是问题，把降级原因说错才是问题。**

### 32b. POST /api/v1/projects/{project_id}/ai-brief

> **路径已按实测更正（2026-08-22）**。原文写的是
> `POST /projects/{id}/ai-brief/regenerate` —— 实测 404。
> 真实做法是对**同一个路径**发 POST。

生成 AI 简报（无新鲜缓存时）并写入缓存。响应体结构与 32a 相同
（外加 `cached: false`，重新生成场景可能带 `stale: true`）。

**请求体**（可选）:
```json
{"force": true}
```

- `force=false`（默认，旧调用方传 `{}` 或省略 body 均兼容）：有新鲜缓存
  直接返回（`cached: true`，**零 LLM 成本**）；无缓存或已过期才生成并写缓存。
- `force=true`：无视缓存强制重新生成（「重新生成」按钮走这里）。

> ~~补一条实测事实：**`GET` 并不是"读缓存"** —— 它在代码里就是
> `return await project_ai_brief(project_id)`，即 POST 的别名，
> 每次都重新生成。所以 `GET` 也会花 LLM 额度。~~
> **2026-09-06 起此事实失效**：GET 改为只读缓存（见 §32a），
> 只有 POST 会触发生成。留着这段是为了让「曾经 GET 会花钱」这件事
> 有据可查 —— 照旧文档集成 GET 的调用方，升级后只会变省钱，不会变错。

---

## 33. llm（LLM 状态）

### 33a. GET /api/v1/llm/status

查询 LLM 多接口轮询与故障转移配置状态。

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "enabled": false,
    "provider_count": 1,
    "total_model_count": 2,
    "candidate_count": 2,
    "selection_strategy": "round_robin",
    "failover_strategy": "provider_aware",
    "strategy_note": "每次调用起点在 provider×model 组合上轮换一格；连接级失败跳过该接口剩余模型，模型级失败只跳过当前模型。轮询是进程内的，多 worker 下不保证全局严格均衡。",
    "providers": [
      {
        "name": "provider-1",
        "base_url": "https://api.openai.com/v1",
        "api_key_masked": "sk-***",
        "has_api_key": true,
        "models": ["gpt-4o-mini", "gpt-4o"],
        "model_count": 2
      }
    ],
    "temperature": 0.3,
    "max_tokens": 512,
    "daily_budget_usd": 1.0,
    "budget_enforced": true,
    "spend_today_usd": 0.0342,
    "calls_today": 7,
    "ledger_error": null,
    "discovery_score_threshold": 0.7
  }
}
```

**调度字段（2026-09-03 新增，ADR-016）**：

| 字段 | 含义 |
| --- | --- |
| `selection_strategy` | 每次调用**从哪个组合开始**。当前 `round_robin` |
| `failover_strategy` | 这一次调用里**遇到失败怎么走**。当前 `provider_aware`：连接级失败跳过该接口剩余模型，模型级失败只跳当前模型 |
| `candidate_count` | 轮询一圈的候选组合数（Σ 每接口模型数） |
| `strategy_note` | 人类可读说明，含多 worker 公平性边界 |

选择与失败刻意拆成两个字段。合成一句话时运维会把「轮询」读成
「失败才切换」—— 那是改造前的行为，而两者对流量分布的含义完全相反。

> `selection_strategy` 是**进程内**轮询：每个 worker 各持一个指针，
> 多实例下不保证全局严格均衡（详见 `docs/OPERATIONS.md §9.5`）。
> 别按「严格均分」验收这个字段。

**预算字段（2026-08-24 新增）**：

| 字段 | 含义 |
| --- | --- |
| `daily_budget_usd` | 配置的日预算上限（`LLM_DAILY_BUDGET_USD`） |
| `budget_enforced` | 预算是否真的会拦。`false` = 配成了 0 或负数 = 不限额 |
| `spend_today_usd` | 当日（UTC）累计估算花费。**账本读不出来时是 `null`，不是 `0`** |
| `calls_today` | 当日成功调用次数 |
| `ledger_error` | 账本读取失败原因，正常为 `null` |

`spend_today_usd` 用 `null` 而不是 `0` 表示"读不出来"是刻意的：
两者都返回 0 的话，**一个坏掉的账本看起来就像一个还没花钱的账本**。
`ledger_error` 非空时，LLM 调用会按 fail-closed 被拒绝（降级回规则引擎），
这是排查方向的关键线索 —— 先查 DB 可写性，不要先怀疑预算配置。

> 此前这个接口只回显 `daily_budget_usd`，也就是"配置里写了多少"，
> 看不到"已经花了多少"。而在 2026-08-24 之前预算根本没在累计 ——
> **只有上限没有用量，连"预算没生效"这件事都看不出来。**

---

## 34. webhook（Alchemy 事件推送）

### 34a. POST /api/v1/webhook/alchemy

Alchemy webhook 回调端点（接收链上事件推送）。

**请求头**: `X-Alchemy-Signature`（HMAC 签名验证）

### 34b. GET /api/v1/webhook/alchemy/status

> **路径已按实测更正（2026-08-22）**。原文写的是 `/webhook/status`
> —— 实测 404。真实路径带 provider 段：`/webhook/alchemy/status`。

查询 webhook 配置状态。

**响应 200**（实测形状）
```json
{
  "ok": true,
  "data": {
    "source_id": "alchemy_webhook",
    "source_type": "webhook",
    "configured": false,
    "webhook_url": null
  }
}
```

---

## 35. auth（鉴权）

### 35a. POST /api/v1/auth/anonymous

签发匿名 token（用于受限 API 访问）。

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "access_token": "eyJ...",
    "token_type": "Bearer",
    "expires_in": 86400,
    "user_id": "anon-abc123def456"
  }
}
```

---

## 36. settings（运行时配置）

### 36a. GET /api/v1/settings/config

返回当前运行时配置的只读快照（密钥只返回是否已设置，不返回明文）。

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "access": { "api_key_set": false, "cors_origins": "http://localhost:3002" },
    "weights": { "WEIGHT_AIRDROP_SIGNAL": 0.18 },
    "flags": { "ENABLE_LLM_ENHANCEMENT": false },
    "sources": { "defillama": { "enabled": true, "has_api_key": false } },
    "automation": { "SCHEDULER_ENABLED": true },
    "platform": { "METRICS_ENABLED": true, "LOG_LEVEL": "info" },
    "thresholds": {
      "CONFIDENCE_THRESHOLD": 0.5,
      "LABEL_FARM_THRESHOLD": 65.0,
      "LABEL_WATCH_THRESHOLD": 50.0
    },
    "llm": { "enabled": false, "providers": [] }
  }
}
```

> 密钥类字段（API_KEY、*_TOKEN 等）只返回布尔值 `has_api_key` / `api_key_set`，不返回明文。

> `thresholds.LABEL_FARM_THRESHOLD` / `LABEL_WATCH_THRESHOLD` 是标签分档下限，
> 真值来自 `app.agents.scorer.LABEL_THRESHOLDS`（不是环境变量），本端点做查表暴露。
> 前端不得自行写死这两个数：它们已经调过一次（v1.1 把 FARM 从 70 降到 65），
> 写死的副本不会跟着变，只会静默变成错的。`tests/api/test_settings.py`
> 里有断言把本端点与 scorer 常量钉在一起。

---

## 37. archive（归档运行历史）

**管理员专属**（`/api/v1/archive` 在 `ADMIN_ONLY_PREFIXES` 内）：响应含各表真实
行数、保留期配置与调度 cron，属运维信息，与 `/settings` 同一口径。

### 37a. GET /api/v1/archive/runs

只读。返回最近若干次归档运行、六档保留策略的当前待清理规模、以及归档调度配置。
**不会触发归档** —— 手动触发用 `python scripts/archive_raw_data.py`。

**查询参数**：`limit`（默认 20，范围 1–200）

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "runs": [
      {
        "id": 12,
        "started_at": "2026-08-22T03:00:00+00:00",
        "finished_at": "2026-08-22T03:00:04+00:00",
        "duration_ms": 4120,
        "trigger": "scheduler",
        "dry_run": 0,
        "status": "success",
        "raw_archived": 18,
        "unprocessed_archived": 460,
        "signals_archived": 0,
        "logs_deleted": 3,
        "raw_archive_pruned": 0,
        "signals_archive_pruned": 0,
        "error_message": null
      }
    ],
    "summary": {
      "total_runs": 12,
      "failed_runs": 0,
      "last_run_at": "2026-08-22T03:00:00+00:00",
      "pending_total": 0
    },
    "policies": [
      {
        "key": "raw_unprocessed",
        "table": "raw_projects",
        "label": "未过分析阈值的采集记录",
        "retention_days": 90,
        "action": "archive",
        "total": 509,
        "pending": 0
      }
    ],
    "schedule": { "enabled": true, "cron": "0 3 * * *", "timezone": "UTC" }
  }
}
```

`trigger` 取值 `scheduler` / `manual` / `api`；`status` 取值 `success` / `failed`。
失败的运行同样会出现在 `runs` 里并带 `error_message` —— 只显示成功会让"归档
连续几天没跑成"看不出来。

`policies` 固定六档：`raw_processed`、`raw_unprocessed`、`signals`、`logs`、
`raw_archive`、`signals_archive`；`action` 为 `archive`（搬入归档表）或
`delete`（直接删除）。`pending` 是"下一次运行会动多少行"的实时预估，与归档器
使用同一组条件。详见 [DATABASE_DDL.md §6](DATABASE_DDL.md)。

---

### 37b. GET /api/v1/scheduler/jobs

只读诊断端点，**管理员专用**（匿名 token 得 403）。返回当前已注册的定时任务
及各自下次运行时间、三个调度开关的真实值、以及**按配置应当注册却没注册**的任务。

不触发任何任务。

#### 为什么有这个端点

`UnifiedScheduler.get_jobs()` 一直存在，但此前没有任何路由暴露它 ——
运维台看不到任务表。归档功能从上线到 2026-08-24 **一次都没被触发过**，
这件事是靠翻数据库（`archive_runs` 表 0 行）才发现的。
有了这张表，「`archive_cleanup` 不在列表里」一眼可见。

#### 响应 200（实测，本机开发配置）

```json
{
  "ok": true,
  "data": {
    "scheduler_state": "running",
    "running": true,
    "timezone": "UTC",
    "jobs": [
      {
        "id": "archive_cleanup",
        "name": "Archive expired raw collection data",
        "next_run_time": "2026-08-26T03:00:00+00:00",
        "owner_switch": "ARCHIVE_SCHEDULER_ENABLED"
      }
    ],
    "job_count": 7,
    "expected_job_count": 7,
    "missing_jobs": [],
    "switches": {
      "SCHEDULER_ENABLED": true,
      "COLLECTION_SCHEDULER_ENABLED": true,
      "ARCHIVE_SCHEDULER_ENABLED": true,
      "COLLECTION_AUTO_RUN_ENABLED": false,
      "NOTIFY_ENABLED": false,
      "VITALS_SCHEDULER_ENABLED": true,
      "LAUNCH_REVIEW_SCHEDULER_ENABLED": true
    },
    "read_error": null,
    "note": null
  }
}
```

`jobs` 按 `next_run_time` 升序 —— 运维最常问的是"下一个要跑的是谁"。

#### `scheduler_state` 的四个取值 —— 「任务表是空的」有四种原因

这是本端点的设计要点。四种情况的处置动作完全不同，
如果只返回 `{"jobs": []}`，它们会长得一模一样，而其中一种是生产事故：

| 取值 | 含义 | 该怎么办 |
|---|---|---|
| `not_initialized` | 调度器对象不存在（`APP_ENV=testing` 时如此） | 生产环境出现即异常，查启动日志 |
| `disabled` | 三个开关全关，调度器没启动 | 正常配置，检查 `.env` 是否有意为之 |
| `running` 且 `job_count` 为 0 | 开关开着、调度器在跑，却一个任务都没注册 | **真故障**，查启动日志 |
| `read_error` | 读取任务表本身失败 | 诊断接口自己坏了，看 `read_error` |

`read_error` 时 `job_count` 与 `missing_jobs` 是 **`null`**，不是 `0` / `[]` ——
与 `/api/v1/llm/status` 的 `spend_today_usd` 同一口径：
读不出来和"确实没有"是两件事，都返回 0 会让一个坏掉的诊断接口
看起来像一个空闲的调度器。

#### `missing_jobs` 的判据

只统计**开关开着、且采集器已启用，却没出现在任务表里**的任务。

采集任务的"应当注册"要问 `collector_registry`，不能只看
`COLLECTION_SCHEDULER_ENABLED`：`scheduler.py:121` 的真实条件是
`if collector and collector.is_enabled()`，**没配 API key 的源不会注册，
那是正常的**。第一版只看总开关，实测报出 5 个假缺失。

方向搞反会让这一栏天天亮红灯，然后被人忽略 —— 那比没有这一栏更坏。

`owner_switch` 告诉运维「这个任务由哪个环境变量控制」，
因为看到"任务不在表里"之后的下一个问题必然是"那我该开哪个开关"。

注意分析任务的真实 id 是 **`analysis_run_queue`**，不是 `daily_analysis`。


---

## 38. notify（决策推送，2026-08-31 新增，管理员专用）

整个 `/api/v1/notify` 前缀在 `ADMIN_ONLY_PREFIXES` 里（匿名 token 403）：
通道配置、发送历史与测试发送都是运维情报 / 运维动作。
事件模型与去重键见 [ACTION_LOOP_DESIGN.md](ACTION_LOOP_DESIGN.md) §2.3。

### 38a. POST /api/v1/notify/test

按当前配置向通知通道发一条测试消息。

**响应 200**（通道已配置且发送成功）
```json
{ "ok": true, "data": { "sent": true, "channel": "telegram" } }
```

**响应 503**（通道未配置 —— fail-closed，与 webhook 未配置同口径）
```json
{ "ok": false, "error": { "code": "NOTIFY_NOT_CONFIGURED", "message": "…" } }
```

**响应 502**（已配置但发送失败，错误来自下游）

### 38b. GET /api/v1/notify/status

配置布尔回显，**不回显任何凭证值**（与 `/webhook/alchemy/status` 同一克制口径）。

**响应 200**（实测形状）
```json
{
  "ok": true,
  "data": {
    "enabled": false,
    "channel": "telegram",
    "telegram_configured": false,
    "discord_configured": false,
    "digest_cron": "0 9 * * *",
    "max_per_run": 20
  }
}
```

### 38c. GET /api/v1/notify/log

出站日志（新→旧），排查「为什么没收到推送」的入口。
查询参数：`limit`（默认 50，≤200）、`status`（可选 `pending / sent / failed`，非法值 422；`failed` 表示重试 3 次全败）。

**响应 200**
```json
{
  "ok": true,
  "data": {
    "items": [
      {
        "id": 1, "event_type": "new_farm", "event_key": "new_farm:p-1",
        "channel": "telegram", "title": "…", "status": "sent",
        "attempts": 1, "last_error": null,
        "created_at": "2026-08-31 09:00:00", "sent_at": "2026-08-31 09:00:01"
      }
    ],
    "count": 1
  }
}
```


---

## 39. participation（参与流水，2026-08-31 新增，匿名 token 可写）

plan/task 两级状态机，按 token 身份（`get_current_user`）隔离 —— **请求体里
没有也不认 `user_id`**（2026-08-30 审核 P1-1 的教训）。设计详见
[ACTION_LOOP_DESIGN.md](ACTION_LOOP_DESIGN.md) §3。

状态机（闭表，非法迁移 422 `INVALID_TRANSITION`）：

- plan：`active ↔ paused`、`→ completed / abandoned`、`completed → active`
- task：`todo ↔ doing`、`→ done / skipped`、`done → todo`（done 记
  `completed_at`，重开清除）

### 39a. POST /api/v1/projects/{id}/participation

创建参与 plan；同项目重复创建 409 `ALREADY_EXISTS`；项目不存在 404。

```json
{ "seed_from_generated": true, "note": "冲积分" }
```

`seed_from_generated=true`（默认）把 §38b 的建议清单导入为任务（按生成 id 去重）。

**响应 200**
```json
{ "ok": true, "data": { "plan_id": 1, "project_id": "proj-1", "seeded_tasks": 6 } }
```

### 39b. GET /api/v1/participation

我的全部 plan（含 tasks 数组），按创建时间倒序。
查询参数：`status`（可选，`active / paused / completed / abandoned`）。

### 39c. PATCH /api/v1/participation/{plan_id}

```json
{ "status": "paused", "note": "先等测试网" }
```

归属不是当前 token 的 plan 一律 **404**（不确认存在性）。

### 39d. PATCH /api/v1/participation/tasks/{task_id}

```json
{ "status": "done", "note": "已完成交互", "due_at": "2026-09-15 00:00:00" }
```

`due_at` 传空串清除。

### 39e. DELETE /api/v1/participation/{plan_id}

删除 plan 并级联删任务。

## 40. roi（收益台账，2026-08-31 新增，匿名 token 可写）

结构化记录「投入了什么 / 拿回了什么」，给权重校准提供**真值** —— 反馈只有
主观四档信号，校准学得到「用户觉得对不对」，学不到「最后有没有领到钱」。
设计详见 [ACTION_LOOP_DESIGN.md](ACTION_LOOP_DESIGN.md) §4。

- `roi_entries` = 投入，kind ∈ `gas / infra / time / other`
- `roi_outcomes` = 产出，event ∈ `token_launched / airdrop_received /
  airdrop_missed / campaign_ended`

**诚实边界**（§4.2，调用方别误读）：

- `amount_usd` 以人工录入为准，MVP 不做链上自动取价 —— 代币价格源是另一个工程。
- `tx_hash` 只是凭证存档，**不自动验证**，它不提供确权语义。
- 汇总**不给时间定价**：`hours` 原样返回，不折算成美元。折算要引入一个凭空
  捏造的时薪，会让 ROI 看起来精确但不可信。
- `roi_ratio` 在成本为 0 时是 `null` 而不是 `0` 或无穷大 —— 零投入下的
  「ROI」没有定义，`0` 会被读成「没赚没赔」，`inf` 会污染下游聚合。

身份：user_id 一律来自 token，**请求体自报被忽略**；归属不匹配一律 404。

### 40a. POST /api/v1/projects/{id}/roi/entries

```json
{ "kind": "gas", "amount_usd": 12.5, "hours": 3, "note": "测试网交互" }
```

`amount_usd` 与 `hours` **至少要填一个**，两者都空返回 422 `MISSING_AMOUNT`；
项目不存在 404。

**响应 200**
```json
{ "ok": true, "data": { "entry_id": 1, "project_id": "proj-1" } }
```

### 40b. POST /api/v1/projects/{id}/roi/outcomes

```json
{ "event": "airdrop_received", "amount_usd": 480, "tokens": 120, "tx_hash": "0x…", "source": "manual" }
```

`source` ∈ `manual / backtest`：人工录入映射为校准的 **live 桶**，
回测导出是 **backtest 桶**，两类样本分开统计、不混算（§4.3）。

**响应 200**
```json
{ "ok": true, "data": { "outcome_id": 1, "project_id": "proj-1" } }
```

### 40c. GET /api/v1/projects/{id}/roi

该项目的 `entries` / `outcomes` 明细，加 `subtotal`（`cost_usd`、`hours`、
`returned_usd`、`tokens`、`net_usd`、`roi_ratio`）。

### 40d. GET /api/v1/roi/summary

跨项目汇总：`totals`（同上六项 + `project_count`）与按项目拆开的 `items`。

### 40e. DELETE /api/v1/roi/entries/{entry_id}

删除一条投入记录。

### 40f. DELETE /api/v1/roi/outcomes/{outcome_id}

删除一条产出记录。

## 41. watched-wallets（领取监控自有地址，2026-09-02 新增，**整前缀管理员锁**）

F4 领取监控（[ACTION_LOOP_DESIGN §5](ACTION_LOOP_DESIGN.md#5-f4-领取监控claim-watch)）
的自有地址清单。webhook 收到链上事件后拿它做匹配，命中就产出 `airdrop_candidate`
事件（站内通知 + F1 推送）。

**整个前缀在 `auth.ADMIN_ONLY_PREFIXES` 里，`GET` 也锁。** 与本文档其它
"读开放写受限"的端点不同：一份「这个人有哪些钱包」的清单，配合公开的链上
数据就能还原出完整持仓与交易史 —— 泄露风险主要在**读侧**，只锁写没有意义。

三条实施约束：

| 约束 | 原因 |
| --- | --- |
| 地址小写归一（写入侧 + 匹配侧都做） | 只做一侧则 UNIQUE 形同虚设（`0xAbC` 与 `0xabc` 各占一行），而 Alchemy payload 返回 EIP-55 混合大小写 |
| 只校验形状 `^0x[0-9a-fA-F]{40}$`，不做 checksum | EIP-55 校验会拒绝全小写地址，而那是区块浏览器与链上工具的常见输出 |
| 地址不可改 | 改地址等于换钱包，而历史命中按地址关联，原地改会让既有通知指向从未监控过的地址 |

`chain` 是闭表：`ethereum` / `arbitrum` / `optimism` / `base` / `polygon`。
收成闭表是因为它会进通知文案，拼写不一致（`ethereum` / `Ethereum` / `eth`）
会让同一条链看起来像三条。

### 41a. GET /api/v1/watched-wallets

列出全部（含 `active=false`），按 `created_at DESC`。

响应 `data`：`wallets[]`（`id` / `address` / `label` / `chain` / `active` / `created_at`）、
`total`、`active_count`。`active` 一律是 bool —— SQLite 存 INTEGER、PG 存 BOOLEAN，
转换统一在读取侧做。

### 41b. POST /api/v1/watched-wallets

登记一个地址。请求体 `address` / `label` / `chain`（默认 `ethereum`）。

| 状态 | code | 触发条件 |
| --- | --- | --- |
| 409 | `ADDRESS_EXISTS` | 地址已登记（比较**不区分大小写**） |
| 422 | `INVALID_ADDRESS` | 形状不合法 |
| 422 | `UNSUPPORTED_CHAIN` | chain 不在闭表内 |

### 41c. PATCH /api/v1/watched-wallets/{wallet_id}

改 `label` / `chain` / `active`，三者至少给一个（否则 422 `NOTHING_TO_UPDATE`）。
请求体里的 `address` 被忽略。

`active=false` 与删除的区别：前者保留登记但停止匹配（临时静音）。Alchemy 控制台
侧的地址清单在 MVP 是手工维护的，所以 `active=false` 时 webhook 仍会收到事件，
只是不再产生 `airdrop_candidate`。

### 41d. DELETE /api/v1/watched-wallets/{wallet_id}

硬删。不存在返回 404。命中记录存在 `notify_log` 里，不依赖本表存活。

### 41e. 对 POST /api/v1/webhook/alchemy 的影响

响应 `data` 增加 `claim_matched`（bool）：本次事件是否命中自有地址并新入库了
一条 `airdrop_candidate`。重投的同一事件返回 `false`（去重，`event_key` =
`claim:{address}:{tx_hash}:{asset}`）。

匹配失败**不影响** webhook 的既有职责与状态码：webhook 一律返回 200
（非 200 会让 Alchemy 反复重投），领取监控的异常被吞掉并记
`webhook.alchemy.claim_watch_failed`。

---

## 42. public-config（评分方法论快照，2026-09-03 新增，**匿名 token 可读**）

### 为什么要有这个端点

前端项目详情页要展示「这个分是按什么权重、什么阈值算出来的」。这两组数
**已经被调过**（v1.1 把 FARM 从 70 下调到 65，权重随校准变动），写死在前端
文案里的数字不会跟着改，只会静默变成错的。

但不能让它去读 `GET /settings/config` —— 那个端点回显：

| 字段 | 泄露什么 |
|---|---|
| `has_api_key`（每个源一项） | 哪些第三方密钥已配置 |
| `base_url` | 各采集源的实际地址 |
| `*_cron` | 全部调度表达式（可推算采集时点） |
| `LLM_DAILY_BUDGET_USD`、`LLM_FALLBACK_PRICE_PER_1M_USD` | LLM 成本与预算 |
| `DB_BACKEND`、`APP_ENV` | 用的哪种数据库、什么环境 |
| `llm.providers` | LLM 提供方清单 |

合起来是一份完整的基础设施画像，必须留在 `ADMIN_ONLY_PREFIXES` 后面。

此前前端代理把管理员密钥**无差别注入所有 `/api/*` 请求**，于是项目详情页这种
面向普通访客的页面也能读到那份画像。拆出本端点是把「展示评分方法论」这个真实
需求与「读取运行时配置」这个管理动作分开 —— 前端代理才有可能只给管理动作注入
管理员密钥（见 GO_LIVE_CHECKLIST §1c）。

### 42a. GET /api/v1/public-config

**鉴权**：匿名 token 或管理员密钥皆可。**注意「非管理员」不等于「免鉴权」** ——
后端中间件在 `settings.api_key` 非空时要求任何请求都带凭据，不带任何头访问会得
**401**（不是 200）。本端点刻意**不放进** `PUBLIC_PREFIXES`。

```json
{
  "ok": true,
  "data": {
    "weights": {
      "WEIGHT_AIRDROP_SIGNAL": 0.18,
      "WEIGHT_NARRATIVE_TIMING": 0.14,
      "WEIGHT_EXECUTION": 0.14,
      "WEIGHT_TEAM_REPUTATION": 0.13,
      "WEIGHT_RISK": 0.13,
      "WEIGHT_TOKENOMICS": 0.11,
      "WEIGHT_COMPETITION": 0.09,
      "WEIGHT_TRANSPARENCY": 0.08,
      "weight_version": "v1.3"
    },
    "thresholds": {
      "LABEL_FARM_THRESHOLD": 65.0,
      "LABEL_WATCH_THRESHOLD": 50.0,
      "CONFIDENCE_THRESHOLD": 0.5
    }
  }
}
```

### 42b. 字段是白名单，不是「整块转发」

顶层**只有** `weights` 与 `thresholds` 两块，`thresholds` 里**只有**上面那三项。

`/settings/config` 的同名 `thresholds` 块混着 `LLM_DAILY_BUDGET_USD`、
`LLM_FALLBACK_PRICE_PER_1M_USD`、`LLM_TEMPERATURE` 等成本与调参项，
所以这里逐个列出要暴露的键，而不是把那一块整体转发过来 ——
将来给 `/settings/config` 加字段时，本端点不会跟着漏。

`tests/api/test_public_config.py` 用**精确相等**（而非「包含」）断言顶层键集合
与 `thresholds` 键集合，并逐项检查响应体不含 `has_api_key` / `base_url` /
`cron` / `DB_BACKEND` / `APP_ENV` / `BUDGET` / `PRICE` / `providers` 等子串。

### 42c. 阈值真值只有一处

`LABEL_FARM_THRESHOLD` / `LABEL_WATCH_THRESHOLD` 来自
`app.agents.scorer.LABEL_THRESHOLDS`，本端点**复用** `settings.py` 的
`_label_threshold()` 查表函数而不是抄第三份 —— 两个端点报不同的 FARM 阈值
比报错更坏。回归 `test_thresholds_match_settings_config_exactly`。

> 实施记录：第一版抄了一份查表逻辑，凭印象写成 `LABEL_THRESHOLDS.get(label, 0)`，
> 而它是 `list[tuple[int, str]]` 而非 dict，直接 AttributeError。这恰好印证了
> 原注释里那句「抄一份就意味着下次再调时有两个地方要改」。

## 43. ai-chat（项目追问对话，2026-09-05 新增）

### 43a. POST /api/v1/projects/{project_id}/ai-chat

针对单个项目的多轮追问问答，是 §32a AI 简报（单向独白）的补充：用户追问
「为什么是这个分」「参与的主要风险」这类静态面板答不了的问题。回答基于
系统注入的项目快照（评分因子 / narrative / team / risk / tokenomics / 融资 /
规则简报 bullets），数据里没有的字段模型被要求明确说没有、不许编造。

**请求体**:
```json
{
  "messages": [
    {"role": "user", "content": "为什么是这个评分？"},
    {"role": "assistant", "content": "……"},
    {"role": "user", "content": "参与的主要风险是什么？"}
  ]
}
```

- `role` 只允许 `user` / `assistant`；**最后一条必须是 `user`**。
- 会话历史由**前端持有**、随请求全量传入，服务端无状态、不落库；
  后端只把最近 12 条发给模型，并以此兜底截断。
- 校验（违反返回 **400**，`code: "INVALID_MESSAGES"`）：非空、≤ 20 条、
  单条 ≤ 2000 字、非空白、末条为 user。校验先于查库执行。
- 项目不存在返回 **404**（与 §32a 同风格）。

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "project_id": "proj-001",
    "project_name": "Nova Protocol",
    "reply": "评分低主要因为团队信息不足……",
    "degraded_reason": null,
    "llm_available": true
  }
}
```

**与 §32a 的关键差异**：本端点**没有规则引擎可回退**（自由问答无法用模板
拼），所以不存在 `mode` 字段；降级时 `reply` 为 `null`，`degraded_reason`
只有三态：

| `degraded_reason` | 含义 | 该怎么办 |
| --- | --- | --- |
| `llm_disabled` | 没配 `OPENAI_API_KEY` 或开关关着 | 配密钥 |
| `budget_exceeded` | **当日 LLM 预算已用完** | UTC 零点自动恢复；要立即恢复就调大 `LLM_DAILY_BUDGET_USD` 并重启 |
| `llm_error` | 所有接口都失败了 | 稍后重试 / 查 `ai_chat.llm_failed` 日志 |

> 预算口径与 §32a 相同：走 `llm_chat` 的日预算闸门，**请求发出之前**检查。
> 注意对话每轮都携带完整项目快照 + 历史，单轮成本高于一次 `ai-brief`；
> 前端输入限 500 字 / 6 轮上下文，就是为了压这个成本。

回归测试：`backend/tests/test_ai_chat.py`（service 降级语义与上下文截断、
路由校验与字段透传，全部 mock `llm_chat`，不联网）。


## 44. project-skips（用户自主「不参与」，2026-09-08 新增）

用户层状态：与系统评分 / veto 无关 —— 系统说「值得」的项目，用户可以因为
系统看不见的现实约束（没资金跑某个赛道）选「不参与」。工作台默认隐藏这些
项目，可随时用「显示不参与」开关再看回来或取消。**刻意不复用
label="IGNORE"** —— 那是模型的结论，跳过是用户的决定，要能被分别撤掉。

### 44a. POST /api/v1/projects/{project_id}/skip

标记项目为「不参与」。幂等：重复标记返回 `already: true`，不产生多行。

**请求体**（可选）: `{"user_id": "default"}`

**响应 200**:
```json
{
  "ok": true,
  "data": { "project_id": "...", "user_id": "default", "skipped": true, "already": false }
}
```
项目不存在 → 404（`NOT_FOUND`）。

### 44b. DELETE /api/v1/projects/{project_id}/skip

取消「不参与」。项目没被标记过时返回 404（`NOT_SKIPPED`）。

### 44c. 列表响应的 skip 联动（/projects 同一路由）

响应项新增 `skipped: bool`，由 `project_skips` 左联得出，按默认匿名用户
口径（`user_id='default'` 匹配或 user_id IS NULL 归属未标注记录），
与 interactions / watchlist 的用户隔离规则一致。新增查询参数
`user_id`：换用户视角看自己的跳过清单时用。

校验组对齐：这组端点是匿名可写 —— 与 watchlist / feedback 同一口径，
在 `test_admin_only_rules.py::ANON_WRITABLE` 里登记了理由。
回归测试：`backend/tests/api/test_skip.py`（幂等、404、用户隔离、列表联动）。


## 45. multi-wallet-strategy（多钱包防女巫与资金策略，US-019 / W12-01）

根据项目女巫审查难度（sybil_factor）、部署阶段（mainnet/testnet）、Perp 成本画像及参与路径，输出多钱包参与梯度建议、资金预估与 4 项防女巫隔离准则。严格遵守纯建议红线，严禁且不提供任何私钥托管或自动化脚本。

### 45a. GET /api/v1/projects/{project_id}/multi-wallet-strategy

获取指定项目的多钱包参与建议（匿名 token 可读）。

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "project_id": "test-project",
    "project_name": "Test Project",
    "status": "recommended",
    "recommended_wallets_min": 1,
    "recommended_wallets_max": 5,
    "recommended_wallets_optimal": 3,
    "tier": "small_cluster",
    "tier_zh": "精品小集群（3-5号）",
    "strategy_summary": "该项目女巫难度中等，建议采用小规模精品集群参与...",
    "capital_per_wallet_usd_min": 50.0,
    "capital_per_wallet_usd_max": 200.0,
    "total_capital_usd_min": 150.0,
    "total_capital_usd_max": 1000.0,
    "capital_notes": "主网交互需预留 Gas 与交互流动性",
    "weekly_hours_per_wallet": 0.5,
    "total_weekly_hours": 1.5,
    "hygiene_guidelines": [
      {
        "rule_id": "zero_wallet_transfer",
        "title": "严禁钱包互转（资金零关联）",
        "description": "所有参与钱包之间绝对不要在链上有直接资金往来。提币必须经由中心化交易所不同子账号独立出金。",
        "severity": "critical"
      }
    ],
    "risk_warnings": []
  }
}
```
项目不存在 → 404（`NOT_FOUND`）。

回归测试：`backend/tests/test_multi_wallet_strategy.py`、`backend/tests/api/test_projects.py`。


## 46. project-timeline（项目演化时间轴与历史指标，Roadmap §24.3 / W12-02）

从 `project_history` 表重构项目跨 run 演化时间序列、阶段跃迁、评分走势与波动率指标。

### 46a. GET /api/v1/projects/{project_id}/timeline

获取项目的演化历史时间轴（匿名 token 可读）。

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "project_id": "test-project",
    "project_name": "Test Project",
    "score_trend": "rising",
    "score_volatility": 4.5,
    "stage_progression": ["testnet", "mainnet"],
    "stage_transitions": [
      {
        "from_stage": "testnet",
        "to_stage": "mainnet",
        "timestamp": "2026-09-01T00:00:00Z"
      }
    ],
    "label_history": ["WATCH", "FARM"],
    "timeline": [
      {
        "snapshot_id": 1,
        "run_id": "run-001",
        "score": 68,
        "label": "WATCH",
        "stage": "testnet",
        "weight_version": "v1.2",
        "created_at": "2026-08-01T00:00:00Z",
        "diff_from_previous_score": 0
      },
      {
        "snapshot_id": 2,
        "run_id": "run-002",
        "score": 82,
        "label": "FARM",
        "stage": "mainnet",
        "weight_version": "v1.2",
        "created_at": "2026-09-01T00:00:00Z",
        "diff_from_previous_score": 14
      }
    ],
    "first_seen_at": "2026-08-01T00:00:00Z",
    "latest_snapshot_at": "2026-09-01T00:00:00Z",
    "snapshot_count": 2,
    "llm_context_summary": "【项目演化画像】项目 Test Project..."
  }
}
```
项目不存在 → 404（`NOT_FOUND`）。

回归测试：`backend/tests/test_project_memory.py`、`backend/tests/api/test_memory_endpoints.py`。


## 47. user-profile（用户偏好画像与记忆向量，Roadmap §24.3 / W12-02）

从用户自主行为（反馈 feedback、流水 interactions、关注 watchlist、跳过 project_skips）动态推断偏好向量，支持个性化加权排序与 GDPR 隐私一键重置。

### 47a. GET /api/v1/user-profile

获取当前用户的推断偏好画像与赛道亲和度向量（匿名 token 可读）。

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "user_id": "default",
    "sector_affinity": {
      "AI": 1.45,
      "L2": 1.2
    },
    "risk_tolerance": "moderate",
    "favorite_sectors": ["AI", "L2"],
    "engagement_summary": {
      "feedback_count": 5,
      "interaction_count": 2,
      "watchlist_count": 3,
      "skip_count": 1,
      "total_signals": 11
    },
    "inferred_at": "2026-09-19T01:00:00Z",
    "is_cleared": false
  }
}
```

### 47b. DELETE /api/v1/user-profile

一键重置当前用户的偏好记忆向量（匿名 token 可写，隐私与 GDPR 合规）。

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "user_id": "default",
    "sector_affinity": {},
    "risk_tolerance": "moderate",
    "favorite_sectors": [],
    "engagement_summary": {
      "total_signals": 0
    },
    "inferred_at": "2026-09-19T01:00:00Z",
    "is_cleared": true
  }
}
```

回归测试：`backend/tests/test_user_memory.py`、`backend/tests/api/test_memory_endpoints.py`。

---

## 48. anomalies

### 48a. GET /api/v1/anomalies

主动扫描全仓评分分布（均值漂移、标签分布偏斜、0分爆发）与数据质量指标（P0/P1 字段完整性、采集时效性、隔离区积压）（W12-04 / DATA_QUALITY.md §4）。

**权限**: 匿名 token / 管理员 API Key 均可（只读诊断）

**查询参数**:
- `force_refresh` (bool, optional, 默认 false): 是否跳过 60 秒内存缓存并强制重新全量巡检

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "overall_status": "healthy",
    "checked_at": "2026-09-19T10:00:00Z",
    "total_anomalies": 0,
    "critical_count": 0,
    "warning_count": 0,
    "info_count": 0,
    "drift_summary": {
      "total_projects": 50,
      "mean_score": 52.4,
      "median_score": 53.0,
      "stddev_score": 14.2,
      "zero_score_count": 1,
      "zero_score_ratio": 0.02,
      "label_counts": {
        "FARM": 12,
        "WATCH": 28,
        "IGNORE": 10
      },
      "label_ratios": {
        "FARM": 0.24,
        "WATCH": 0.56,
        "IGNORE": 0.2
      },
      "baseline_mean": 50.0,
      "mean_drift": 2.4,
      "out_of_bounds_count": 0
    },
    "quality_summary": {
      "p0_completeness": 1.0,
      "p1_completeness": 0.94,
      "p0_missing_count": 0,
      "p1_missing_count": 3,
      "quarantine_pending": 0,
      "stale_sources": [],
      "total_sources_monitored": 5
    },
    "anomalies": []
  }
}
```

回归测试：`backend/tests/test_anomaly_detection.py`、`backend/tests/api/test_anomaly_endpoints.py`。

---

## 49. auth (用户认证与会话管理)

### 49a. POST /api/v1/auth/anonymous

签发一个匿名 Bearer token，用于访问受保护 API 端点。无需认证（V2 兼容）。

**权限**: 无需认证（公开）

**响应 200**:
```json
{
  "access_token": "eyJhbGciOi...",
  "token_type": "Bearer",
  "expires_in": 259200,
  "user_id": "anon-3b7c8e9f1a2d"
}
```

### 49b. POST /api/v1/auth/register

用户注册端点。创建新用户并返回 JWT Access Token 与 Refresh Token。首位注册用户自举为 admin，后续用户默认 viewer。

**权限**: 无需认证（公开）

**请求体**:
```json
{
  "email": "user@example.com",
  "password": "SecurePassword123",
  "display_name": "Alpha Hunter"
}
```

**响应 200**:
```json
{
  "access_token": "eyJhbGciOi...",
  "refresh_token": "eyJhbGciOi...",
  "token_type": "Bearer",
  "expires_in": 900,
  "user": {
    "id": "usr_9f1a2d3b4c5e",
    "email": "user@example.com",
    "display_name": "Alpha Hunter",
    "role": "admin",
    "is_active": true,
    "created_at": "2026-09-19T10:00:00Z"
  }
}
```

### 49c. POST /api/v1/auth/login

用户登录端点。验证邮箱与密码，成功后返回 JWT 与 Refresh Token，并创建持久化 Session。

**权限**: 无需认证（公开）

**请求体**:
```json
{
  "email": "user@example.com",
  "password": "SecurePassword123"
}
```

**响应 200**: 同注册响应。

### 49d. POST /api/v1/auth/refresh

使用 Refresh Token 刷新 Access Token。校验 Token 签名、过期与 sessions 表有效性。

**权限**: 无需认证（公开）

**请求体**:
```json
{
  "refresh_token": "eyJhbGciOi..."
}
```

**响应 200**: 同注册响应。

### 49e. POST /api/v1/auth/logout

登出当前设备会话。将当前 Access Token 的 JTI 记入黑名单，并撤销对应 Session。

**权限**: JWT 认证

**请求体** (可选):
```json
{
  "refresh_token": "eyJhbGciOi..."
}
```

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "message": "Logged out successfully"
  }
}
```

### 49f. POST /api/v1/auth/logout/all

全设备登出端点。将当前 Access Token 记入黑名单，并撤销该用户的所有设备 Sessions。

**权限**: JWT 认证

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "message": "All sessions revoked",
    "revoked_sessions": 3
  }
}
```

### 49g. GET /api/v1/auth/me

获取当前登录用户的个人基本信息与角色。

**权限**: JWT 认证或管理员 API Key

**响应 200**:
```json
{
  "id": "usr_9f1a2d3b4c5e",
  "email": "user@example.com",
  "display_name": "Alpha Hunter",
  "role": "admin",
  "is_active": true,
  "created_at": "2026-09-19T10:00:00Z"
}
```

回归测试：`backend/tests/test_auth_jwt.py`、`backend/tests/api/test_auth_endpoints.py`。

---

## 50. user-preferences (用户偏好设置，W12-08)

### 50a. GET /api/v1/user/preferences

获取当前登录用户的偏好配置（赛道偏好权重、风险偏好、偏好阶段、通知与界面主题等）。若尚未设置则返回默认配置。

**权限**: JWT 认证或管理员 API Key（匿名 Token 返回 401）

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "sector_preferences": {
      "L2": 1.2,
      "Restaking": 0.8,
      "GameFi": 0.5
    },
    "risk_tolerance": 0.7,
    "preferred_stage": ["testnet"],
    "notifications": {
      "telegram": "username_or_chatid",
      "new_farm_alert": true,
      "daily_digest": true
    },
    "language": "zh",
    "theme": "dark"
  }
}
```

### 50b. PUT /api/v1/user/preferences

全量更新当前登录用户的偏好配置并持久化入库。

**权限**: JWT 认证或管理员 API Key

**请求体**:
```json
{
  "sector_preferences": {
    "L2": 1.2,
    "Restaking": 0.8
  },
  "risk_tolerance": 0.6,
  "preferred_stage": ["testnet", "mainnet"],
  "notifications": {
    "daily_digest": true
  },
  "language": "en",
  "theme": "light"
}
```

**响应 200**: 同 GET 响应结构。

### 50c. PATCH /api/v1/user/preferences

增量合并更新当前登录用户的偏好配置（字段级覆盖，字典级浅合并）。

**权限**: JWT 认证或管理员 API Key

**请求体** (所有字段可选):
```json
{
  "risk_tolerance": 0.8,
  "theme": "dark"
}
```

**响应 200**: 同 GET 响应结构。

### 50d. DELETE /api/v1/user/preferences

清除当前登录用户的偏好配置，重置为默认值（GDPR §25.9 隐私合规）。

**权限**: JWT 认证或管理员 API Key

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "sector_preferences": {},
    "risk_tolerance": 0.5,
    "preferred_stage": [],
    "notifications": {},
    "language": "zh",
    "theme": "dark"
  }
}
```

回归测试：`backend/tests/test_user_preferences.py`、`backend/tests/api/test_user_preferences_endpoints.py`。

---

## 51. api-keys (API Key 管理与认证，W12-09)

### 51a. GET /api/v1/api-keys

列出当前登录用户的 API Key 列表（脱敏显示，不包含原始密钥）。admin 用户可通过 `?all=true` 查询全仓 Key。

**权限**: JWT 认证或管理员 API Key

**响应 200**:
```json
{
  "ok": true,
  "data": [
    {
      "id": "key_1a2b3c4d5e6f7081",
      "user_id": "usr_9f1a2d3b4c5e",
      "name": "CI Pipeline Key",
      "role": "analyst",
      "last_used_at": "2026-09-19T10:30:00Z",
      "expires_at": "2027-09-19T10:00:00Z",
      "is_revoked": false,
      "created_at": "2026-09-19T10:00:00Z"
    }
  ]
}
```

### 51b. POST /api/v1/api-keys

创建新的可撤销 API Key。生成的明文 `raw_key` 仅在本次响应中返回一次，数据库仅存储其不可逆 bcrypt 哈希。非 admin 用户不可越权授予高于自身角色的权限。

**权限**: JWT 认证或管理员 API Key

**请求体**:
```json
{
  "name": "Trading Bot Key",
  "role": "analyst",
  "expires_in_days": 90
}
```

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "key": {
      "id": "key_1a2b3c4d5e6f7081",
      "user_id": "usr_9f1a2d3b4c5e",
      "name": "Trading Bot Key",
      "role": "analyst",
      "last_used_at": null,
      "expires_at": "2026-12-18T10:00:00Z",
      "is_revoked": false,
      "created_at": "2026-09-19T10:00:00Z"
    },
    "raw_key": "ak_1a2b3c4d5e6f7081_random_high_entropy_secret_string_here"
  }
}
```

### 51c. DELETE /api/v1/api-keys/{key_id}

撤销指定的 API Key。撤销后使用该 Key 进行鉴权将立即被拒绝（HTTP 401）。非 admin 用户仅可撤销归属于自身的 Key。

**权限**: JWT 认证或管理员 API Key

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "message": "API key revoked successfully",
    "key_id": "key_1a2b3c4d5e6f7081"
  }
}
```

回归测试：`backend/tests/test_api_keys.py`、`backend/tests/api/test_api_keys_endpoints.py`。

---

## 52. user-data (GDPR 数据可携带权与账户注销，W12-11)

### 52a. GET /api/v1/user/data

导出当前登录用户的所有个人数据（反馈、events、偏好、关注、交互流水、参与计划、ROI 台账、API Keys 元数据等）为结构化 JSON（GDPR §25.9 数据可携带权 / ADR-008 §6）。敏感字段（`password_hash`、`key_hash`）绝不导出。

**权限**: JWT 认证或管理员 API Key

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "exported_at": "2026-09-19T14:30:00Z",
    "user": {
      "id": "usr_9f1a2d3b4c5e",
      "email": "alice@example.com",
      "display_name": "Alice",
      "role": "analyst",
      "is_active": true,
      "last_login_at": "2026-09-19T14:00:00Z",
      "created_at": "2026-09-19T10:00:00Z",
      "updated_at": "2026-09-19T14:00:00Z"
    },
    "preferences": {
      "sector_preferences": {"L2": 1.2},
      "risk_tolerance": 0.7,
      "language": "zh",
      "theme": "dark"
    },
    "feedback": [],
    "events": [],
    "watchlist": [],
    "project_skips": [],
    "interactions": [],
    "participation_plans": [],
    "participation_tasks": [],
    "roi_entries": [],
    "roi_outcomes": [],
    "api_keys": []
  }
}
```

### 52b. DELETE /api/v1/user/account

彻底注销当前登录用户账户（GDPR §25.9 被遗忘权 / ADR-008 §6）：
1. **反馈去标识化**：`feedback.user_id` 置 `NULL`，切断身份关联的同时保留校准样本供模型训练；
2. **私有数据硬删除**：物理删除 `events`（行为遥测）、`watchlist`、`project_skips`、`interactions`、`notification_reads` 等；
3. **凭据销毁**：当前 JWT JTI 记入黑名单，物理清理 `sessions` 与 `api_keys`；
4. **释放邮箱**：删除 `users` 记录，原邮箱可重新注册。

**权限**: JWT 认证或管理员 API Key

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "user_id": "usr_9f1a2d3b4c5e",
    "status": "deleted",
    "message": "Account successfully deleted and data de-identified/erased",
    "deidentified_feedback_count": 3,
    "deleted_events_count": 12
  }
}
```

回归测试：`backend/tests/test_gdpr.py`、`backend/tests/api/test_gdpr_endpoints.py`。

---

## 53. ha (高可用与选主状态，W12-03)

### 53a. GET /api/v1/ha/status

查询当前节点的集群高可用（HA）与分布式选主状态（ADR-008 §4 / W12-03）。
包含当前实例是否为 Leader、当前有效 Leader 的实例标识、租约到期时间、心跳周期以及当前节点运行时选主状态。
该端点为公开只读端点，用于负载均衡健康探测、网关调度路由及多实例运维监控。

**权限**: 公开只读（无需凭据）

**响应 200**:
```json
{
  "ok": true,
  "data": {
    "ha_enabled": true,
    "instance_id": "inst-a1b2c3d4",
    "is_leader": true,
    "current_leader": "inst-a1b2c3d4",
    "lease_expires_at": "2026-09-20T10:15:30Z",
    "heartbeat_interval_seconds": 3,
    "lease_ttl_seconds": 10,
    "status": "leader"
  }
}
```

当 HA 未启用 (`ha_enabled=false`) 时，所有实例均独立运行调度器，`is_leader` 默认为 `true`，`status` 为 `"standalone"`。

回归测试：`backend/tests/test_leader_election.py`、`backend/tests/api/test_ha_endpoints.py`。

## 54. GET /api/v1/project-identity/aliases

列出项目身份别名（来自 `dedup_keys.source IS NOT NULL` 的行）。`source` 为 NULL 的
历史行不参与解析，也不会出现在这里。

**查询参数**：`project_id`（可选）、`source`（可选：`manual` / `backfill` / `auto`）、
`limit`（默认 500，最大 5000）。

**响应 200**:

```json
{
  "ok": true,
  "data": {
    "aliases": [
      {
        "id": 12,
        "dedup_key": "uniswap::DEX",
        "project_id": "0b0f7a4e-...",
        "name_raw": "uniswap",
        "sector_raw": "DEX",
        "source": "backfill",
        "confidence": 0.9,
        "notes": "backfill: 既有 projects 行"
      }
    ],
    "total": 1
  },
  "error": null
}
```

## 55. POST /api/v1/project-identity/aliases

新增或覆盖一条**手工**别名（`source=manual`，优先级最高，可覆盖回填/自动推断）。
别名键格式 `name::Sector`；`name::*` 是名称级别名，仅手工可配置，表示该名称下所有
赛道都归到同一项目。管理员专属（匿名 token 返回 403）。

**请求体**:

```json
{ "dedup_key": "uniswap protocol::de-fi", "project_id": "0b0f7a4e-...", "notes": "官方改名" }
```

`dedup_key` 会先归一化（`normalize_name` / `normalize_sector`），因此
`uniswap protocol::de-fi` 与 `Uniswap::DeFi` 等价。

**响应 200**: `{"ok": true, "data": {"applied": true, "alias_key": "uniswap::DeFi", ...}}`

**错误**：400 别名键非法 / 名称级键非手工来源；409 写入被更高优先级别名保护。

## 56. DELETE /api/v1/project-identity/aliases/{alias_id}

删除一条别名。只写 `dedup_keys`，不改动任何项目数据（`projects` / `project_history`
原样保留，未命中别名后自动回落旧 uuid5）。管理员专属。

**响应 200**: `{"ok": true, "data": {"alias_id": 12, "deleted": true}}`；别名不存在返回 404。

## 57. POST /api/v1/project-identity/resolve

调试端点：查看某个名称 + 赛道最终解析到哪个 `project_id`，以及命中的层级。

**请求体**: `{"name": "Uniswap Protocol", "sector": "defi"}`

**响应 200**:

```json
{
  "ok": true,
  "data": {
    "project_id": "0b0f7a4e-...",
    "name_key": "uniswap",
    "sector_key": "DeFi",
    "alias_key": "uniswap::DeFi",
    "source": "manual",
    "confidence": 1.0,
    "matched": "manual_exact",
    "is_legacy": false
  }
}
```

`matched` 取值：`manual_exact` / `manual_name` / `backfill_exact` / `auto_exact` /
`auto_name` / `legacy`。`legacy` 表示没有别名命中，走的是与改造前完全一致的
`uuid5("name::sector")`。

## 58. POST /api/v1/project-identity/aliases/backfill

把既有 `projects` 行的 `(name, sector)` 钉成 `backfill` 别名。**默认 dry-run**
（`apply=false` 只出报告），`apply=true` 才写库。管理员专属。

冲突只报告、绝不自动合并：
`alias_points_elsewhere`（别名已指向别的 project_id）、
`multiple_projects_share_key`（多个 projects 行共享同一别名键，存量重复）。

**请求体**: `{"apply": false, "limit": 1000}`

**响应 200**:

```json
{
  "ok": true,
  "data": {
    "apply": false,
    "scanned": 702,
    "already_pinned": 0,
    "candidate_count": 699,
    "conflict_count": 3,
    "applied": 0,
    "candidates": [{ "dedup_key": "aave::Lending", "project_id": "...", "name": "Aave", "sector": "Lending" }],
    "conflicts": [{ "dedup_key": "nexus::L1", "reason": "multiple_projects_share_key", "project_ids": ["...", "..."] }],
    "source": "backfill"
  }
}
```

命令行等价入口：`cd backend && python scripts/backfill_project_aliases.py`（dry-run）、
`--apply`（写库）、`--json`（完整报告）。
