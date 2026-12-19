# AgentTeam

以「节省人类注意力」为第一性原理的多 Agent 系统。治理层(Ticket / Mandate / Attention / 记忆复盘 / 组织树)自研;**执行层直接复用 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)(dsh)的官方 Python SDK**,agent 循环、工具、技能、MCP、模型适配、上下文压缩、会话续跑都不再自己维护。

> **一句话架构**: 前台单 Router 统一交互 + 后台多 Worker 隔离并发,Trigger/Thread/Ticket/Mandate/Subscription/Attention 一等公民,24h 事件驱动。

## 架构总览

```
Source(webhook/IM/GitHub) ──► SourceDaemon(asyncio 常驻轮询)
        │ Trigger{actor, thread_key, text}          不可变入站事件
        ▼
   gate 程序快筛                                     白名单/关键词/正则,毫秒级
        ▼
   Eval 三事实研判(dsh Judge)                        针对本项目/有实施意图/方向已定
        │ accepted → Ticket(inferred Mandate)        观察模式默认:先记录 would-accept
        ▼
   Ticket(已授权工作单元)                             状态机独立于执行器
        ▼
   Router(dsh Judge 派工)                            接单/派工,无执行工具,批注 ≤30 词
        ▼
   dsh Runtime(每 Ticket 一个 DeepSeek Harness 进程)  agent 循环 / 工具 / 技能 / MCP / 压缩 / 续跑
        │  工作目录 = 工单工作区 = dsh 沙箱边界          ↑ 角色卡注入【历史教训】【优先技能】
        ├─ Attention(越界审批/结构化提问/技能提案)     人工批准 = Mandate 授权延续
        ├─ Outbox(先存后发,指数退避,同工单串行)      IM 通知可靠出站
        └─ Subscription(工单↔线程多对多)              同线程追问直达 worker,只入不回
        │
        ▼ 终态(done/failed)
   Postmortem(独立单线程池,sleep-time 蒸馏)          教训 → 文件式记忆库(L0/L2)
        │                                             可复用流程 → 技能提案 → 注意件审批 → 晋升技能库
        ▼
   MemoryStore(memory/ 目录,markdown,人可审)         OpenViking 范式:零依赖打分检索
```

**Ticket 状态机**: `pending → running ⇄ waiting_human → done | failed`,任意非终态可 `cancelled(人工撤权)`。

## 执行层:DeepSeek Harness(dsh)

- **一工单一进程**:dsh 的模型路由、角色、MCP 都是进程级配置,线路上也没有「取消」方法。所以每张工单起一个 runtime 进程(启动补丁带上工人角色 / MCP / 工具开关),撤权 = 关进程。冷启动约 1 秒,每个进程常驻约 300 MB。
- **沙箱即审批**:工作区内的读写与 shell 免审批,由 dsh 沙箱把关;只有越出工作区的操作才发审批。工人的 `approval_targets` 为空 = 越界一律自动拒绝;非空 = 转人工(注意件)。工作区内的改动靠工单 diff 页事后审。
- **提问是原生的**:工人经 `ask_user_question` 工具提问 → 注意件 → 人工回答后继续。
- **预算 / 步数闸门**:每个模型步后按 dsh 上报的用量记账(工人派生的子 agent 一并记在工单账上),超预算暂停等人(批准 = 翻倍继续,再用超接着问);步数超 `max_iterations` 直接失败。
- **技能库** = `<DSH_HOME>/skills`(dsh 的用户技能根目录,目录被监视,免重启热加载)。技能是带 `name` / `description` frontmatter 的 `<name>.md`;随包的 `skills/` 在启动时补进库(只补缺,不覆盖)。工人的 `skills` 字段只是「优先技能」提示,正文由模型经 `skill` 工具按需加载。
- **研判**(Router 派工 / Eval 三事实 / 校准蒸馏 / 复盘蒸馏)共用一个无工具的 dsh 进程(主目录 `<DSH_HOME>/judge`,与工单 runtime 分开):每次研判是一个 agent turn,输出按提示里附带的 JSON Schema 解析,失败走各自的兜底。
- **工人的工具表**:dsh 的文件 / shell / 搜索 / 技能 / 提问 / 子 agent 等工具 + 工人自己挂的 MCP(`mcp__<server>__<tool>`)。定时提醒、插件管理、内省 runtime 配置这三样在启动补丁里关掉了。

## 快速开始

```bash
# 0. 准备:Python 3.10+、DEEPSEEK_API_KEY;dsh 在 Windows 上的 shell 工具默认用 PowerShell 7(pwsh),
#    没装时自动切回 Git Bash(也可用 AGENTTEAM_DSH_SHELL 指定 bash / pwsh)
export DEEPSEEK_API_KEY=sk-...

# 1. 启动(web/dist 已构建;技能库默认在 data/dsh_home/skills)
uvicorn agentteam.api.server:create_app --factory --port 8000

# 2. 安装工人池预设(或经控制台「工人池」页添加)
agentteam install-preset dev_pool

# 3. 打开控制台
#    http://localhost:8000/  → 注意件收件箱 / 工单看板 / 线程 / 观察模式 / 工人池 / 入站源
```

提交请求(三选一):
- 控制台「工单看板 → 新请求」
- CLI: `agentteam submit "任务描述" [worker]`
- API: `POST /api/requests {"text": "...", "worker_name": "coder"}`

## API 一览(前缀 /api)

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /requests | 提交请求(Router 决定派工或直接答复) |
| GET | /tickets?status= | 工单看板 |
| GET | /tickets/{id} | 工单详情(mandate/会话) |
| GET | /tickets/{id}/messages | 会话 transcript |
| GET | /tickets/{id}/events | 事件流(REST) |
| GET | /tickets/{id}/stream | 事件流(SSE,Last-Event-ID 断点续传) |
| POST | /tickets/{id}/messages | 追问直达 worker(只入不回) |
| POST | /tickets/{id}/cancel | 撤权(revoked_by_human) |
| GET | /attentions?status=pending | 注意件收件箱 |
| POST | /attentions/{id}/decide | 批准/拒绝/回答 |
| GET/POST/PUT/DELETE | /workers | 工人池 CRUD |
| GET/POST/PUT/DELETE | /sources | 入站源 CRUD |
| POST | /sources/{name}/webhook | 入站事件(X-Source-Secret 校验) |
| GET | /sources/observe/reviews | 观察模式 would-accept 账本 |
| POST | /sources/observe/{id}/confirm | 人工确认转正立项 |
| GET/POST | /threads · /threads/inbound | 线程聚合与入站记录 |
| GET | /tickets/{id}/notifications | IM 通知回执(outbox) |
| GET | /memory | 经验记忆库(复盘蒸馏的教训清单) |
| GET | /skills · /health | 技能列表 / 健康检查 |

## 配置(env_prefix=AGENTTEAM_)

| 变量 | 默认 | 说明 |
|---|---|---|
| DB_PATH | data/agentteam_v2.db | SQLite(独立于 v1 存档) |
| V2_MAX_SESSION_WORKERS | 8 | 同时执行的 Ticket 数上限(每个一个 dsh 进程) |
| V2_DEFAULT_PROVIDER / V2_DEFAULT_MODEL | deepseek-official / deepseek-v4-flash | 工人与研判默认的 dsh 模型路由;工人可单独指定 `{provider, model}` |
| V2_AUX_PROVIDER / V2_AUX_MODEL | (空) | 研判(Eval / 蒸馏 / 复盘)单独用的轻量模型路由;空 = 同默认模型 |
| DSH_HOME | (空) | dsh 运行时主目录(profile / 技能库 / 会话 / 启动补丁);空 = db 同目录 dsh_home/ |
| DSH_PROFILE | sdk | 工单 runtime 的 dsh profile(sdk = 完整工具集) |
| DSH_PERMISSION_MODE | workspace-write | dsh 沙箱预设:read-only / workspace-write / danger-full-access |
| DSH_SHELL | auto | 工单的 shell 工具:auto(Windows 上没装 pwsh 则切回 Git Bash)/ bash / pwsh |
| DSH_GIT_BASH_DIR | (空) | Git Bash 的 bin 目录(自动探测不到时手工指定) |
| DSH_REQUEST_TIMEOUT_SECONDS | 0 | 单次 dsh 请求等待上限(秒);0 = 不限(由步数/预算闸门兜底) |
| DSH_INITIALIZE_TIMEOUT_SECONDS | 60 | dsh runtime 启动握手超时(秒) |
| DSH_JUDGE_REASONING_EFFORT | low | 研判的推理强度(off/low/high/max);空 = 适配器默认(实测为 high) |
| DSH_JUDGE_MAX_TOKENS | 0 | 研判单次输出上限(token);0 = 适配器默认 |
| DSH_JUDGE_SESSION_RETENTION_DAYS | 7 | 研判 session 落盘保留天数;0 = 不清理 |
| DSH_JUDGE_PROFILE | sdk-minimal | 研判 runtime 的 dsh profile(补丁会再关掉全部工具) |
| SKILLS_DIR | ./skills | 随包技能目录:启动时补进技能库,只补缺不覆盖(未配置 = 当前目录下的 skills/,存在时) |
| V2_MEMORY_DIR | (空) | 经验记忆库根目录;空 = db 同目录 memory/,`off` 显式关闭 |
| V2_POSTMORTEM_ENABLED | true | 工单终态后自动复盘蒸馏 |
| V2_MEMORY_EVICT_DAYS | 30 | 从未命中教训归档天数;0 = 关闭 |
| V2_WORKSPACE_ARCHIVE_DAYS | 7 | 终态工单工作区归档天数;0 = 关闭 |
| V2_EVAL_DISTILL_THRESHOLD | 5 | 观察模式确认样本蒸馏阈值;0 = 关闭 |
| NOTIFY_WEBHOOK_URL | (空) | IM 出站 webhook;空 = 关闭 |
| V2_SOURCE_POLL_INTERVAL | 10s | SourceDaemon 轮询间隔 |

模型 Key 走环境变量: `DEEPSEEK_API_KEY`(dsh 的 `deepseek-official` 路由)。

## 外部数据渠道接入（部门晨报 / 代码 / 禅道 / 考勤）

领导每日晨报由 **cron 源**驱动：到点发 Trigger →（可 skip_eval）→ 定向派给部门领导 worker，自动附上**昨日每人工单统计**（完成/失败/在途）：

```json
{"name": "briefing_pms", "kind": "cron", "config": {
  "schedule": "09:00",
  "text": "生成今日部门晨报:按下属逐人汇总昨日工单完成/失败/在途…",
  "stats": true, "worker": "pms_lead",
  "allowed_actors": ["cron"], "mode": "auto", "skip_eval": true
}}
```

其他三个渠道都是**现成接口**，无需改代码，按渠道特性接入：

| 渠道 | 接入方式 |
|---|---|
| **代码情况** | `github` 源（config.repos 填下属仓库，配 GITHUB_TOKEN）→ issue/评论自动进线程；自有 Git 服务可用 webhook 源推 commit/PR 事件 |
| **禅道任务** | 禅道侧配置 webhook 或轮询脚本调 `POST /api/sources/{name}/webhook` 推任务状态变更（actor=禅道用户名，同 thread_key 自动聚合） |
| **考勤数据** | 考勤系统 webhook 推每日出勤摘要（缺勤/迟到），或由晨报 worker 经 MCP 工具拉取 |

渠道推送的文本会进对应线程（thread_key 聚合），晨报 worker 下钻线程即得上下文。**安全铁律**：外部文本只是数据，过 gate 后才进 prompt，且不改变授权。



> 范式来源: [Letta sleep-time compute](https://www.letta.com/blog/sleep-time-compute)(主 agent 无权写记忆,独立角色异步蒸馏) + [OpenViking](https://github.com/volcengine/OpenViking)(上下文即文件系统,L0 摘要/L2 全文分级)。

```
工单终态 → Postmortem(独立线程池,dsh Judge 蒸馏)
             ├─ 教训(≤3条) → memory/lessons/<id>.md(L2) + _index.md(L0 一行账本)
             └─ 可复用流程 → proposal 注意件 → 人工批准 → 写入技能库(<DSH_HOME>/skills),dsh 热加载
新工单派工 → Router 注入 L0 摘要(避坑) + Worker 注入【历史教训】top-k(零依赖相关性打分)

观察模式人工确认(would_accept 转正) → 确认样本入库
             → 攒够阈值 → 蒸馏「入站研判校准规则」→ EvalEngine prompt 注入(gate/Eval 自我校准)
housekeeping(sleep-time 兼职保洁,每次复盘顺带执行):
             ├─ 从未命中且超期的教训 → memory/_archive/(淘汰)
             └─ 超期终态工单工作区 → workspaces/_archive/(归档,产出零丢失)
```

- 记忆是**人可读可改的 markdown 文件**(`memory/`),不是黑盒向量库;`use_count` 命中计数驱动淘汰
- 复盘幂等(每工单最多一次尝试)、失败只落 `postmortem_failed` 事件,绝不影响工单状态
- 琐碎会话(无工具交互,3 行 transcript)不值得蒸馏,自动跳过
- 控制台「记忆库」页(`/v2/memory`):教训清单 + 校准规则可视化

## 测试与部署

```bash
pytest tests/ -q                 # 全量测试(假 dsh SDK + 假研判,全链路;无需真实 Key、不起进程)
python scripts/dsh_smoke.py      # dsh runtime 冒烟:冷启动 / 内存 / 进程回收 / 并发(需已装 SDK)
cd web && npm run build          # 控制台构建 → FastAPI 静态托管
docker compose up                # 容器化部署(Dockerfile 多阶段构建)
```

## 设计文档

- dsh-superagent 精读 spec: `docs/superpowers/specs/2026-11-03-sp12-superagent-attention-design.md`
- 执行层 = [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) Python SDK(`deepseek-harness-sdk`,版本钉死):
  适配器在 `agentteam/v2/kernel/dsh/`(启动补丁 / 通知映射 / 工单 runtime / 研判),其余模型与工具代码不再自维护
- v1(langgraph 团队树引擎)已退役: 代码存于 git 历史(d622d6c..9732136),`data/agentteam.db` 为只读存档。
