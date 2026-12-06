---
name: autodl
description: 管理 AutoDL 云端 GPU 实例：开机、关机、刷新临期实例、查询实例状态、获取 SSH 连接信息。普通实例（控制台实例）用 scripts/autodl_manager.py 安全适配器管理（内置危险动作拦截、凭据脱敏、诊断分类）；容器实例 Pro（ID 以 pro- 开头）用官方 Rest API。触发场景：用户提到 AutoDL、需要开/关 GPU 实例、查实例状态/列表、刷新实例/实例保鲜、要 SSH 连接信息、控制云端算力资源。触发词：autodl、开机、关机、启动实例、停止实例、刷新实例、实例保鲜、release countdown、refresh、实例状态、实例列表、SSH连接、GPU实例、power_on、power_off、snapshot。负面边界：不负责实例内操作（SSH 内命令另用 ssh-remote-workflow）。
---

# 🔌 AutoDL 实例管理 Skill

> **强制前置步骤**：每次使用本 skill，先执行
> `python -X utf8 scripts\autodl_manager.py refresh`（无需参数，详见第 0 节）。

双通道管理 AutoDL GPU 实例。**先判断实例类型，再选通道**：

| 实例类型 | 判定方法 | 管理通道 |
|---|---|---|
| 普通实例（控制台开的） | ID 形如 `015c4bb84b-d1e7e35f`（无 pro- 前缀） | `scripts/autodl_manager.py` 安全适配器（见通道 A） |
| 容器实例 Pro | ID 以 `pro-` 开头（如 `pro-76576c61fdf1`） | 官方 Rest API（见通道 B） |

> **边界（重要）**：本 skill 只负责**实例/作业生命周期**（开机、关机、SSH 凭据、`adl submit/status/cancel`）。
> **实验完成后的自动反馈、前端监控、唤醒 agent** 不属于本 skill，归 auto-research 的子技能
> `experiment-monitor` 的 `runmon` CLI/daemon。`adl submit` 只提供 `exit-code` 事实；需要通知时在提交后用
> `runmon register`（或直接 `runmon submit`）注册完成事件，不要在本 skill 内实现轮询/前端。

---

## 0. 每次使用前：实例保鲜（refresh，必做）

AutoDL 的**已关机实例连续 15 天没有开机就会被释放**（数据盘删除）。每次本 skill 被调用时，
**第一步先执行下面这一行**（不需要实例 ID、不需要 `--confirm`）：

```powershell
python -X utf8 scripts\autodl_manager.py refresh
```

它做的事：

1. 通过控制台自己的实例 API **全量读取**（`page_size=100`，不受页面分页竞态影响），用 `stopped_at` 精确计算 15 天释放倒计时；
2. 只挑**已关机**且剩余时间 `< 5 天` 的实例（`--days N` 改阈值）；
3. 按剩余时间从少到多，逐个通过控制台 API 执行 **无卡模式开机（`payload=non_gpu`）→ 轮询到 `running` → `power_off` → 轮询到 `shutdown`**，重置 15 天倒计时；
4. 用 `start_mode` 核实确实是无卡模式；若意外变成 `gpu`，立即关机并中止（绝不偷占 GPU）；
5. 最后重新读 API，核对倒计时确实变大（回执里 `reset_verified: true`）。

**无卡模式并发约束（平台限制：同一时间最多 2 个）：**

- 本命令同一时刻只刷新 1 个实例，严格串行；
- 开始前和**每次开机前**都用 API 重新数当前无卡模式实例；若已有 2 个，返回 `blocked: nocard_slot_limit`，**不会**冒险开机；
- 若 API 返回「无卡实例已达上限」，立即中止，不继续堆实例。

**安全语义：**

- 只处理**已关机**实例；运行中的实例不碰（运行中不会触发 15 天释放倒计时）；
- 开机后必须等到 `running` 才执行关机；关机失败会重试一次，仍失败则中止后续刷新并输出 `left_running_warning`；
- **默认跳过 `disk_health_status=alert`**（系统盘接近满，平台警告关机后可能无法再开机）：输出 `skipped[].reason=disk_alert` 和 `disk_warnings`；先清理磁盘，或显式加 `--include-disk-alert` 覆盖；
- `refresh` 是唯一**免 `--confirm`** 的写命令：它只做「无卡开机 + 立即关机」的保鲜循环，不销毁/释放任何实例；
- 只看计划不执行：`refresh --dry-run`；
- 调整阈值/单次上限：`refresh --days 6 --max-instances 3`；
- 强制连磁盘预警实例一起刷新：`refresh --days 6 --include-disk-alert`。

> 如果 `refresh` 返回 `all_ok: false`，**不要阻塞用户当前的实例操作**；把 `failed` / `blocked` /
> `left_running_warning` / `disk_warnings` 原样告知用户即可。当前实例数据里若出现 `5天20小时` 这类
> 「超过 5 天」的实例，默认不会刷新；需要提前保鲜时用 `--days 6`。

---

## 通道 A：普通实例 → autodl_manager.py 安全适配器

### 环境校验（调用前）

```powershell
python -X utf8 scripts\autodl_manager.py --help   # 失败则: pip install autodlctl
Test-Path "$env:USERPROFILE\.config\autodlctl\storage_state.json"
```

- 登录态文件（storage state）路径：`~/.config/autodlctl/storage_state.json`
- 失效时重新登录：`autodlctl auth --headless false --pause-seconds 150`（弹出浏览器，用户手动登录后自动保存）
- 底层是 Playwright 驱动本机 Chrome
- 适配器依赖 `autodlctl`（pip 包，MIT License，© 2026 LINGHAO ZHANG）与 `playwright`（Apache-2.0）

### 命令手册

| 操作 | 命令 |
|---|---|
| 列出实例（全分页） | `python -X utf8 scripts\autodl_manager.py list` |
| 过滤 | 加 `--query <文本>` / `--status` / `--gpu-model` / `--limit` / `--sort-by` |
| 实例详情（硬件/镜像/计费，只读） | `python -X utf8 scripts\autodl_manager.py detail --instance "<ID 或名称>"` |
| 诊断（API 字段 + 分类，只读） | `python -X utf8 scripts\autodl_manager.py diagnose --instance "<ID 或名称>"` |
| 检查 GPU（开机前必查，只读） | `python -X utf8 scripts\autodl_manager.py check-gpu --instance "<ID 或名称>"` |
| SSH 凭据（已运行实例，与 start 解耦） | `python -X utf8 scripts\autodl_manager.py ssh-info --instance <完整ID> [--reveal-credentials]` |
| 状态监听（只记录变化，绝不自动操作） | `python -X utf8 scripts\autodl_manager.py watch --instance <ID> --interval 60 --max-runs 60 [--out log.txt]` |
| 开机（预览，需 --confirm） | `python -X utf8 scripts\autodl_manager.py start --instance <完整ID> --mode gpu\|nocard [--confirm]` |
| 强制尝试开机（跳过 GPU 预检） | `start --instance <完整ID> --mode gpu --confirm --skip-gpu-check` |
| 关机（预览，需 --confirm） | `python -X utf8 scripts\autodl_manager.py stop --instance <完整ID> [--confirm]` |
| 开机后取 SSH 信息 | `start --confirm --reveal-credentials`（仅当用户明确要密码时） |
| 查余额 | `python -X utf8 scripts\autodl_manager.py balance` |
| 刷新临期实例（保鲜，自动执行，无需实例 ID） | `python -X utf8 scripts\autodl_manager.py refresh` |
| 只看刷新计划（不开关机） | `python -X utf8 scripts\autodl_manager.py refresh --dry-run` |
| 调整刷新阈值/单次上限 | `python -X utf8 scripts\autodl_manager.py refresh --days 6 --max-instances 3` |
| 强制连磁盘预警实例一起刷新（谨慎） | `python -X utf8 scripts\autodl_manager.py refresh --days 6 --include-disk-alert` |

### 铁律（违反即事故）

1. **写操作（start/stop）只接受完整 container_id**（正则校验），不接受名称/模糊文本；名称只用于只读命令。先 `list` 查出 ID 再操作。
2. **默认只输出操作预览**，必须显式 `--confirm` 才真正执行；操作后适配器会重读控制面 API 输出回执（started_at/stopped_at/status_at）。
3. **危险词硬拦截**：确认弹层的标题或按钮含 销毁/释放/删除 立即中止。注意弹层正文的说明文字（如"GPU将会释放"）不是危险信号，只有标题/按钮命中才拦截。
4. **gpu 模式开机前必查 GPU**：先 `check-gpu --instance <ID>`（或看 list 的 gpu_supply/gpu_free）。主机 GPU 不足时 `start --mode gpu` **默认直接拦截**（返回 `blocked: gpu_unavailable`），反复试没有意义；改 `--mode nocard` 或等待/换实例。只有 `--skip-gpu-check` 才强制尝试——即便如此，平台仍会弹"空闲GPU不足"框，适配器识别后自动中止，不会误开机。
5. **SSH 密码默认 [REDACTED]**，绝不写进会话日志/文件；`--reveal-credentials` 仅在用户明确要求时使用。
6. **禁止无证据断言**：实例被关但无定时关机、无 OOM 时，verdict 只能是 `control_plane_shutdown`（原因仅在 AutoDL 后台可见），回复用户"需提交工单/查后台日志定责"，不得编造"机房维护""风控"等结论。
7. **`refresh` 是唯一免 `--confirm` 的写命令**：它只对已关机且临期实例执行「无卡开机 → 等运行中 → 关机」，不销毁/释放任何实例；平台最多 2 个无卡实例，refresh 串行执行，已有 2 个时直接 `blocked: nocard_slot_limit`，不得绕过；默认跳过 `disk_health_status=alert`，避免把系统盘接近满的实例关到无法再开机。

### SSH 凭据获取路由（重要，避免 agent 向用户索要密码）

AutoDL 实例的 SSH 端口/密码在每次开机后可能变化。**不要依赖静态配置**（如 `agentsshcli` 的 `~/.agent-ssh-cli/config.json`），除非该条目是刚创建且验证过的。

| 场景 | 正确做法 |
|---|---|
| 需要 SSH 连接一个 AutoDL 实例 | 先 `ssh-info --instance <ID>` 获取当前 endpoint；密码默认脱敏，仅用户明确要求时加 `--reveal-credentials` |
| 实例刚由 `start --confirm` 开机 | `start --confirm --reveal-credentials` 直接返回凭据 |
| 实例已经是运行中（别人开的/之前开的） | `ssh-info --instance <ID> [--reveal-credentials]`，与 start 解耦 |
| `agentsshcli` 连接失败（端口/密码错误） | 先用 `ssh-info` 确认当前 endpoint，再决定是更新 `agentsshcli` 配置还是直接用适配器 |
| 实例未运行 | `ssh-info` 会报错（凭据仅运行时存在）；需要先 `start` |

**铁律：在向用户索要 SSH 密码之前，必须先尝试 `ssh-info`。** 如果 `ssh-info` 失败（实例未运行/浏览器异常），再向用户确认。

### 开机模式选择（agent 必须主动判断，不能只等 GPU 不足）

`start --mode` 由**任务类型**决定，不是等 GPU 不足才用无卡模式：

| 任务类型 | 模式 | 理由 |
|---|---|---|
| 跑代码/训练/推理/GPU 计算 | `--mode gpu`（默认） | 需要 GPU |
| **只检查/修改代码、看文件、配置环境、查日志（不跑 GPU 任务）** | `--mode nocard` | 不占 GPU、更省钱，照样能 SSH 操作 |

**无卡模式纪律（铁律）：**
- 无卡模式是独立的开机方式（CPU 受限），**不是** CPU 实例的普通开机
- 无卡模式开机入口在实例行的「更多」下拉菜单中（「无卡模式开机」）
- 用无卡模式完成检查/修改后，**必须** `stop --instance <完整ID> --confirm` 关机——无卡模式同样按量计费，任务结束立即关
- GPU 实例 GPU 不足时行内只有「无卡模式开机」按钮（`--mode gpu` 会报错提示），按任务类型改 `--mode nocard` 重试即可

### 状态名对照（重要，旧脚本用错词会反复误判）

| 控制台显示 | 适配器状态 | 含义 |
|---|---|---|
| 运行中 | `running` | 实例已开机（无卡模式显示"运行中 无卡模式"） |
| 已关机 | `stopped` | 实例已关机 |
| 开机中 | `starting` | 正在开机 |
| 关机中 | `stopping` | 正在关机 |
| 开机失败 | `error` | 开机失败（常见原因：GPU 不足） |

历史脚本用 `power != '已开机'` 判断会永远误判——正确判断是 `已关机` 才算关机。

### 网络断连 vs 真关机判定矩阵（diagnose 输出 verdict）

| 控制面 status | SSH 可达 | verdict | 结论 |
|---|---|---|---|
| running | 否 | `network_issue` | 实例没关机，是网络/网关问题，重试连接即可 |
| stopped + timed_shutdown_at.Valid | — | `timed_shutdown` | 设置了定时关机 |
| stopped + oom_killed | — | `oom_killed` | 内存耗尽被关 |
| stopped（无定时/无 OOM） | — | `control_plane_shutdown` | 平台侧关机，原因需查后台日志/工单，**不得臆断** |
| running | 是 | `unknown` | 一切正常 |

`ssh_reachable` 只在 running 时探测（socket 连接 proxy_host:ssh_port）。

### 标准工作流（普通实例）

```mermaid
graph TD
    A0[每次使用 skill 先跑 refresh 保鲜] --> A[收到普通实例操作请求]
    A --> B[list 查实例列表/状态]
    B --> C{用户给了完整 ID 还是名称?}
    C -->|名称/模糊| D[list 结果里挑出目标实例, 向用户确认 ID]
    C -->|完整 ID| D
    D --> E{操作类型}
    E -->|开机| E0[check-gpu 查 GPU]
    E0 --> E0a{GPU 充足?}
    E0a -->|否| E0b[blocked: gpu_unavailable, 建议 nocard/等待/换实例]
    E0a -->|是| F{任务要跑 GPU 吗?}
    F -->|是| F1[start --mode gpu --instance <ID>] --> F2[预览] --> F3{用户确认?} --> F4[加 --confirm 执行, 输出回执]
    F -->|否, 只检查/改代码/配置| F5[start --mode nocard --instance <ID>] --> F6[预览] --> F7{用户确认?} --> F8[加 --confirm 执行]
    F8 --> F9[任务完成立即 stop --confirm 关机]
    E -->|关机| G[stop --instance <ID>] --> G1[预览] --> G2{用户确认?} --> G3[加 --confirm 执行, 输出回执]
    E -->|查 SSH 信息| H[实例已运行时 start 无副作用已跳过 或 --reveal-credentials]
    E -->|查状态| I[list --query 过滤 或 detail]
    E -->|原因不明关机| J[diagnose 看 verdict, 按矩阵回复, 需要时提交工单]
```

### Windows 输出处理（实测结论，勿改）

- **`python -X utf8 -m autodlctl` / 适配器输出是严格 UTF-8**；直接跑 `autodlctl` 子进程是 **CP936/GBK**。统一用适配器（内部已强制 `-X utf8`），PowerShell 5.1 下加前缀 `$OutputEncoding = [Console]::OutputEncoding = [System.Text.Encoding]::UTF8` 防乱码。
- 中文乱码是显示层问题，文件/数据本身正常；判断成功看 `success: true/false` 字段。
- PowerShell 5.1 管道可能给 stdout 加 BOM，脚本内已处理；手工读 JSON 时用 `python -X utf8` 解码。

---

## 通道 A.2：Managed Lifecycle CLI（autodl-safe / adl）

当任务需要「托管运行 + 自动关机」时用本通道，不要裸跑 auto_recover 类脚本。

### 命令面

| 操作 | 命令 |
|---|---|
| 注册别名（存 alias→ID，不存密码） | `adl profile add qikan --instance <完整ID> --mode gpu` |
| 前台托管运行（自动开机+建 lease+刷新活动；超时/agent 退出后任务继续托管） | `adl exec qikan -- python train.py --epochs 10` |
| 后台提交 | `adl submit qikan -- python train.py` |
| 任务列表/状态/日志/取消（TERM→KILL） | `adl jobs` / `adl status <job_id>` / `adl logs <job_id> --tail 100` / `adl cancel <job_id>` |
| 传输/单命令（确保开机+刷新活动） | `adl upload qikan f.txt /root/f.txt` / `adl download qikan /root/r.txt r.txt` / `adl shell qikan -- nvidia-smi` |
| 保活/释放 | `adl hold qikan --for 2` / `adl release qikan` |
| 后台控制器（**只 STOP+RENEW，无 START**） | `adl supervisor start/status/stop/once` |
| 环境体检 | `adl doctor`、`adl host-key`、`adl host-key --replace --instance <ID>` |
| lease 状态 | `adl lease [--instance <ID>]` |

### 铁律（Managed 通道专属）

1. **前台 CLI 是唯一有 START 权限的组件**；supervisor 代码路径不含 start（有测试强制）。用户手动关机 → lease 永久 `REVOKED`，永不自动重启。
2. **idle 判定**：无活跃 job/operation/shell + 无 hold + 远端状态已知 + 无外部 GPU 进程，连续 25 分钟才关机（两阶段复核）。注册 job 运行中永不因 idle 关机；GPU 利用率低不算 idle。
3. **72h 平台保险**：lease 创建即设 AutoDL 定时关机 now+72h，剩余<24h 滚动续期；只取消自己创建且时间戳匹配的 timer（CAS）；非 CLI timer 绝不覆盖（冲突报警）。
4. **凭据只在系统 Keyring**；SQLite 不存密码/cookie/token/原始命令；host key TOFU（变化硬拦截，`host-key trust --replace` 显式重信）。
5. **远端命令必须走 wrapper 前台运行**，禁止命令内 `nohup &`/tmux/screen 绕过托管。
6. **SSH 认证失败 → DEGRADED**（暂停自动关机、优先保任务），绝不触发开机。

### 快速示例

```powershell
adl profile add qikan --instance 015c4bb84b-d1e7e35f
adl exec qikan -- python train.py        # 自动开机，前台跟随；断开后任务继续
adl supervisor start                     # 空闲 25 分钟后自动关机，72h 保险兜底
```

## 通道 B：容器实例 Pro → 官方 Rest API

### API 基础信息

- **Host**: `https://api.autodl.com`
- **认证方式**: `Authorization: <token>`（请求头，**不加** Bearer）
- **Token 存放**: 本地 `config.json` 的 `api_token` 字段（部署目录各自独立，不入 Git）
- **前置条件**: 个人实名认证或企业认证
- **注意**: 普通实例（控制台实例）**不在**此 API 范围内，Pro 实例列表独立

### 可用接口

| 操作 | 方法与路径 | 关键参数 |
|---|---|---|
| 开机 | `POST /api/v1/dev/instance/pro/power_on` | `instance_uuid`(必填), `payload:"gpu"`(必填,仅支持有卡模式), `start_command`(可选) |
| 关机 | `POST /api/v1/dev/instance/pro/power_off` | `instance_uuid` |
| 查状态 | `GET /api/v1/dev/instance/pro/status` | `instance_uuid`，返回 `running`/`stopped` 等 |
| 实例详情(含SSH) | `GET /api/v1/dev/instance/pro/snapshot` | `instance_uuid`，返回 `ssh_command`/`proxy_host`/`root_password`/`ssh_port` |
| 实例列表 | `POST /api/v1/dev/instance/pro/list` | `page_index`, `page_size`（**skill 必须先 list 拿 UUID**） |
| 创建实例 | `POST /api/v1/dev/instance/pro/create` | 按量计费, `gpu_spec_uuid`/`image_uuid`/`cuda_v_from`/`req_gpu_amount` 等 |
| 释放实例 | `POST /api/v1/dev/instance/pro/release` | `instance_uuid`（**先关机**） |
| 保存镜像 | `POST /api/v1/dev/instance/pro/image/save` | `instance_uuid`, `image_name` |
| 私有镜像列表 | `POST /api/v1/dev/instance/pro/image/private/list` | `page_index`, `page_size` |

成功判断：响应 `code === "Success"`。官方文档：`https://api.autodl.com/docs/instance_pro_api/`

### Pro 实例标准流程

1. **先 `list` 拿 instance_uuid**（用户说"开机/关机/查状态"但没给 ID 时，先列出来让用户确认）
2. 开机：`status` → 若 `stopped` 则 `power_on` → 轮询 `status` 直到 `running` → `snapshot` 取 SSH 信息
3. 关机：`status` → 若 `running` 则 `power_off` → 轮询直到 `stopped`

---

## 💡 使用示例（向用户展示）

- "每次开始前先刷新临期实例" → 通道 A `refresh`（只看计划用 `refresh --dry-run`）
- "帮我给 autodl 实例开个机" → 通道 A，先 `list` 确认 ID → `start --confirm`
- "查一下实例 <ID> 的状态" → 通道 A `list --query` 或 `diagnose`
- "把实例 xxx 关掉" → 通道 A，先确认 ID → `stop --confirm`
- "为什么我的实例又关机了" → 通道 A `diagnose`，按判定矩阵回复，原因不明时建议提交工单
- "我要连 autodl 实例 xxx，把 SSH 信息给我" → 通道 A 已运行实例用 `start --instance <ID> --confirm --reveal-credentials`（或提示用户控制台复制）
- "pro-76576c61fdf1 开机" → 通道 B（ID 带 pro- 前缀）

## ⚠️ 注意事项

- **开机/关机会改变实例状态并产生费用**，执行前向用户确认实例 ID 和影响；start/stop 默认预览，加 `--confirm` 才执行；`refresh` 是唯一例外（见第 0 节）
- **无卡模式（`--mode nocard`）只用于不跑 GPU 任务的场景**（检查/改代码、配置环境），任务结束必须立即 `stop --confirm` 关机
- **每次使用本 skill 先跑 `refresh`**：通过控制台 API 只对剩余 <5 天（`--days`）的已关机实例做「无卡开机 → 等运行中 → 关机」保鲜；平台最多 2 个无卡实例，refresh 串行执行，已有 2 个时返回 `blocked: nocard_slot_limit`；磁盘预警实例默认跳过，先清理磁盘或显式 `--include-disk-alert`
- 按量计费实例关机后 GPU 会被释放（控制台原文），再次开机可能遇到 GPU 不足无法开机——提醒用户
- SSH 密码是敏感信息，只在用户需要连接时展示，不写入任何日志/文件
- Token 与登录态文件都是敏感信息，不外泄、不进 git
- autodlctl 的 storage state 里含登录 cookie，禁止复制到共享目录
- Pro API 的 `payload` 只支持 `"gpu"`（有卡模式）；无卡模式只能走 autodlctl
- 关机 15 天后实例会被自动释放（数据盘删除），长停机前提醒用户备份到 `/root/autodl-fs`
- Pro API 需实名认证；若 401/权限错误，检查 token 是否过期或账号认证状态

## 🧪 测试

```powershell
python -X utf8 -m pytest tests -v     # 202 个纯函数单测：状态机/危险拦截/脱敏/诊断分类/API 归一化/release 倒计时/refresh 规划/无卡并发/磁盘预警/lease/idle/failsafe CAS/job wrapper(fake SSH)/supervisor 权限边界
```

## 📂 文件结构

```
autodl/
├── SKILL.md                    # 本文件（双通道 + Managed 通道）
├── config.json                 # Pro API token 配置（本地，不入 Git）
├── pyproject.toml              # autodl-safe 包（autodl-safe / adl 入口）
├── src/autodl_safe/
│   ├── cli.py                  # 命令面（profile/exec/submit/jobs/.../doctor）
│   ├── control_plane.py        # 电源/定时关机操作（PowerClient）
│   ├── credentials.py          # Keyring 存储 + 控制台凭据读取
│   ├── ssh.py                  # Paramiko + TOFU + key 优先
│   ├── jobs.py                 # 远端 job wrapper（进程组/start-token/日志）
│   ├── leases.py               # idle 决策引擎（纯函数）
│   ├── failsafe.py             # 72h 保险策略（CAS/续期/冲突）
│   ├── supervisor.py           # 后台控制器（STOP+RENEW only）
│   ├── models.py / state.py    # 领域模型 + SQLite(WAL) + 审计
│   └── browser.py              # Playwright 公共原语
├── scripts/
│   └── autodl_manager.py       # 安全适配器（兼容入口，普通实例）
├── tests/                      # 202 个纯函数单测
├── sync-deploy.ps1             # 本地开发：部署到 ~/.cline + ~/.workbuddy（不入 Git）
└── .githooks/                  # 本地 pre-commit(pytest)/post-commit(同步)（不入 Git）
```

本地状态目录 `~/.autodl-safe/`：`state.db`（SQLite WAL，无凭据）、`known_hosts`（TOFU）、`supervisor.lock`（leader lock）、`supervisor.log`。

`~/.config/autodlctl/storage_state.json`：autodlctl 登录态（本地，不入 Git）。