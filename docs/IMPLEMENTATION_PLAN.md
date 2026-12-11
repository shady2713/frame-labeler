# frame-labeler 实施计划（v1.2）

> 本文档基于权威需求规格 [REQUIREMENTS.md](./REQUIREMENTS.md)（v1.2）、[TECHNICAL_DESIGN.md](./TECHNICAL_DESIGN.md) 与 [FEATURE_LIST.md](./FEATURE_LIST.md) 编制，定义阶段门禁、核心数据契约真值表（工单 1 签收件）、首批可领取工单、阶段 1 交付波次及待取证外部发布门槛。阶段 2 细化待阶段 0 与首个本机闭环签收后展开。

---

## 1. 阶段依赖、门禁与并行边界

### 1.1 阶段顺序与出口证据

| 阶段 | 功能号与推进顺序 | 进入下一步的硬证据 |
|---|---|---|
| **阶段 0 · 外部契约摸底** | 工单 2（`M0-01` 真实模型探针与坏帧阈值校准）与工单 3（`M0-02` CVAT 最小往返样包）可并行；合成夹具与假端点可先行准备。 | `M0-01` 留存脱敏真实输入、响应、解析夹具、坏帧过滤开关对照及完整帧/分、P95、带宽指标；`M0-02` 在目标 CVAT 版本完成 COCO 1.0 JSON 与 `cvat_yolo_ultralytics.zip` 导入再导出，逐图核对图名、类别 ID、框数与坐标容差。仅交付合成替代件时，阶段 0 标记为 **待签收**。 |
| **阶段 1 · 本机核心与 MVP** | 工单 4（骨架、`.gitattributes`、正式 9 表迁移、CSRF、Ubuntu 启动器）→ 工单 5（假端点最小纵向闭环）→ **Wave 1B**（完整设置/白名单/端点密钥 + 200+ 对象库 + **独立模型测试台 M4 优先可用**）→ **Wave 1C**（全量媒体换源/坏帧/去重 + 切片/NMS + 200+ 多节点亲和并发与任务小样）。`M10-01` 随各模块同步交付。 | 先交假端点本机闭环证据，再按功能单验证换源/满盘/启动双向对账、乱序 CAS 接管、200+ 类按组估算与派发、测试台 EXIF 烘焙/隔离与共享限流，以及 Ubuntu 22.04/24.04 双净机双击启动、停止与冲突弹窗记录。契约未闭合时暂停受影响模块合入与放量。 |
| **阶段 2 · 复核与导出联调** | `M8` 复核工作区与 `M9` 双模式导出（复用 `M0-02` 契约与同一活跃结果集合）可并行实现，最终由 `M10-02` 真实端到端验收收口。 | 验证旧页复核 `409`、并发删帧/删任务保护、导出失败清理暂存、`FILTERED_ONLY` 在预标注与严格包中的准确分流；真实无人机视频跑通并在目标 CVAT 完成导入再导出核对后签收交付。 |

### 1.2 并行与环境防坑边界

- **共享契约单人收口**：SQLite 9 表 DDL、单活状态机与核心结果读写 API 由单一负责人维护，避免并发改动导致数据结构分叉；外部探针、CVAT 样包、前端页面与模型测试台围绕稳定接口并行推进。
- **Windows 开发机 ↔ Ubuntu 目标机纪律**：
  - 仓库根目录在工单 4 即落地 `.gitattributes`，强制 `*.sh`、`*.desktop`、`*.py` 使用 **LF** 行尾符，杜绝 Windows CRLF 推送后在 Ubuntu 执行脚本报 `$'\r': command not found`；
  - 自动化测试分为两层：**跨平台单测**（SQLite 原子迁移、全路径 CAS、状态机互斥、解析/护栏/NMS、三态聚合、导出契约，本机即可运行）与 **Ubuntu 实机验收**（`flock` 单实例、`.desktop` 启动器、`0600` 权限、同盘硬链接、`ffmpeg` 旋转/VFR、`ufw` 网段隔离）。

---

## 2. 核心数据契约真值表（工单 1 签收件）

> 工单 1（核心数据契约补丁）已合入 v1.2 规格与技术方案。以下 16 条边界用例作为 DDL、调度、复核、导出与安全模块的强制自动化单测基线，签收本表即正式关闭工单 1 并解锁正式 9 表 DDL 实现。

| 用例号 | 契约域 | 前置状态 / 输入 | 事件与时序 | 期望 DB / API / 导出结果 | 对应模块 |
|---|---|---|---|---|---|
| `C-01` | 全路径 CAS（迟到成功） | 批次 #1 由节点 A 持有 `lv=1, aid=A1` | 租约回收（`lv=2`）并派给节点 B（`lv=3, aid=B1`）；随后 A1 迟到返回有效检测框 | A1 提交因 `lease_version/attempt_id` 不匹配 `rowcount=0` 回滚丢弃；B1 后续正常提交，零双写框、零旧覆盖 | `dispatcher` / `M7-05` |
| `C-02` | 全路径 CAS（迟到失败/超时/429） | 同 `C-01`，B 已持 `lv=3, aid=B1` | A1 的超时回收、解析失败或 HTTP 429 回调晚到 | 失败/回收 SQL 校验同一 CAS 条件得 `rowcount=0` 丢弃；B1 仍 `RUNNING`、`retry_count` 不增加、节点 B/A 新 `health_epoch` 不受污染 | `dispatcher` / `M7-05` |
| `C-03` | 冷却/暂停回池预算分离 | 批次 #1 `retry_count=0`，节点 A 突发连接拒绝 | 节点 A 进入冷却，批量回收其下 `RUNNING` 批次 | 批次回到 `PENDING`，`lease_version += 1`、`attempt_id = NULL`、`reclaim_count = 1`，**`retry_count` 仍为 0** | `dispatcher` / `M7-06` |
| `C-04` | 单活任务并发互斥 | 任务 A（`QUEUED`）、任务 B（`PAUSED`），无活任务 | 并发调用 `POST /tasks/A/start` 与 `POST /tasks/B/resume` | `uq_tasks_single_active` 硬保仅 1 个事务成功并递增 `run_epoch`，另一请求返回 `409 CONFLICT` | `state_machine` / `M7-03` |
| `C-05` | 全冷却暂停与人工恢复 | 任务选 2 节点，均连续报错进入冷却 | 第 2 节点冷却触发任务检查 | 任务转 `PAUSED（ALL_ENDPOINTS_UNAVAILABLE）` 停止派发；人工修复后点“继续”清空冷却、递增 `health_epoch` 与 `run_epoch` 恢复执行 | `state_machine` / `M7-06` |
| `C-06` | 停稳态变更门禁与幂等 | 任务处于 `RUNNING`；后暂停为 `PAUSED` | `RUNNING` 时调 `append-targets`/`retry-failed`/`rerun-endpoint`；`PAUSED` 后连调两次相同 `append-targets` | `RUNNING` 均返 `409`；`PAUSED` 首次按稳定 `target_id` 追加新 `batch_index` 并推进 `plan_version` 与 `frames.result_revision`，第二次无重复批次 | `batching` / `M7-03` |
| `C-07` | 活跃集合与 NMS 幽灵抑制 | 同帧切片 0 框 A 抑制切片 1 同类框 B（`B.suppressed_by = A`） | 停稳态按节点重跑使切片 0 批次作废（`is_active=0`，保留原 `status`），新切片 0 批次终败（`FAILED`） | 作废与终败事务均重算该帧 NMS；B 的 `suppressed_by` 自动清零恢复可见，旧 A 仍可追溯但不参与聚合与导出 | `tiling` / `M6-04` |
| `C-08` | `FILTERED_ONLY` 保守归 `UNJUDGED` | 单帧两类：A 有合法框，B 仅检出 1 个 `<8px` 被滤框（`TOO_SMALL`） | 批次 `finish_reason="stop"` 正常完成并分别触发两种模式导出 | `target_view_judgments`：A=`POSITIVE`、B=`UNJUDGED（FILTERED_ONLY:TOO_SMALL）`；`labels.csv` 为 `A=1, B=""`；CVAT 预标注包导出该帧且 `incomplete_review.csv` 列出 B；模型全覆盖严格包**排除**该帧 | `guardrails` / `export` / `M6-05` / `M9-02` |
| `C-09` | 非正常结束与分类漏答 | `DETECTION` 返回 `finish_reason="length"` 或 `"content_filter"`；`CLASSIFICATION` 漏答批内目标 C | 触发重试耗尽达终态失败 | 绝不写 `NEGATIVE (0)`；批内目标全部写 `UNJUDGED` 并记录 `TRUNCATED`/`CONTENT_FILTER`/`PARSE_ERROR` | `parsers` / `M6-01` / `M6-02` |
| `C-10` | 完整网格覆盖与缺行聚合 | `GRID_2X2`（4 视图）：情况 1 为 3 `NEGATIVE` + 1 缺行/失败；情况 2 为 1 `POSITIVE` + 1 `UNJUDGED` + 2 `NEGATIVE` | 聚合帧级 `(frame_id, target_id)` | 情况 1 帧级 `UNJUDGED`（CSV 空）；情况 2 帧级 `PRESENT (1)` 且 `has_partial_coverage = 1`，预标注包入 `incomplete_review.csv`，严格包排除 | `repositories` / `M6-05` |
| `C-11` | 端点冻结、跨模式禁混与密钥 fail-closed | 节点 1（`DETECTION`）与节点 2（`CLASSIFICATION`）；任务快照冻结节点 1 `config_version=1` | 尝试混选建任务；中途改节点 1 `model`；改 `base_url` 时在步骤间模拟崩溃；删已引用节点 1 | 跨模式建任务返 `400`；改 `model` 递增 `config_version` 使旧任务拒派该节点；`base_url` 变更先删旧密钥且发请求前不匹配直接 fail-closed；删已引用节点返 `409` 引导归档退役 | `endpoints` / `secrets` / `M2-03` / `M7-01` |
| `C-12` | 按组实际批次数估算 | 200 目标分 40 组（每组 5 类），`batch_size=10`，`GRID_3X3`（9 视图） | 调 `/api/tasks/estimate`、创建冻结任务并跑假端点 | 估算、冻结 `batch_plan` 与假端点实收严格一致：`40 批/视图 × 9 视图 = 360 基础请求/保留帧`（非错误值 180） | `batching` / `M7-01` |
| `C-13` | 原子迁移与跨任务去重外键 | 新库迁移中途注入 DDL 错；高版本库（`user_version=99`）；任务 B 帧 `duplicate_of` 指任务 A 帧 | 启动重试；删除任务 A；尝试插入错配 `frame_id` 的子判定行 | 中途失败全量回滚可重试；高版本库拒启；删任务 A 成功、`duplicate_of` 置 `NULL` 且 `duplicate_of_file_name` 保留；错配子行被复合外键拒绝 | `migrations` / `M1-01` / `M5-05` |
| `C-14` | 复核乐观锁与导出保护 | 帧当前 `result_revision=4`，旧浏览器停在 `v3`；任务正在构建导出包 | 旧页提交 `mark-reviewed(expected_revision=3)`；并发调 `DELETE /tasks/{id}`；模拟导出中途异常 | 复核返 `409 CONFLICT` 不覆盖 `v4`（人工删帧记录不受影响）；并发删任务返 `409`；导出异常 `finally` 释放锁并删 `.staging-*` | `review` / `export` / `M8-04` / `M9-01` |
| `C-15` | 启动双向对账与重启暂停 | 存在 `RUNNING` 任务与租约、`tmp/` 残文件、无库行孤立帧图、以及 1 条物理文件已被删除的 `RETAINED` 帧 | 模拟 `SIGKILL` 后重启服务 | 路由开放前自动清临时与孤立文件、缺物理文件帧标 `MISSING_FILE` 不派不导、滞留租约回 `PENDING`（`lv+1, aid=NULL`）、任务置 `PAUSED（SERVER_RESTARTED）` | `recovery` / `M1-02` |
| `C-16` | 同源 CSRF 与测试台隔离/限流 | 跨站 `Origin` 调 `POST /system/shutdown`；上传 EXIF 方向 6 照片至测试台；主任务+测试台+小样+探活四路并发打同一节点（`max_concurrency=4`） | 执行上述并发与安全探测 | 跨站或无 `X-Requested-With` 返 `403`；EXIF 照片烘焙为正立像素且框对齐；任意时刻该节点在途请求 `<= 4` 且主任务保底不饿死；正式 9 表零写入 | `csrf` / `playground` / `limiter` / `M1-03` / `M4-01` / `M4-04` |

---

## 3. 首批可领取工单

### 工单 1：核心数据契约补丁与真值表（已完成 · 待提交签收）
- **状态**：三份规格文档已升级至 v1.2，第 2 节真值表已落盘；本次推送后正式关闭，直接解锁生产 9 表 DDL 与调度模块。

### 工单 2：模型探针、解析夹具与坏帧过滤阈值校准（`M0-01`）
- **领取时机**：可立即与工单 3、工单 4 并行。
- **改动范围**：仅限 `scripts/phase0_probe_model.py`、脱敏解析夹具与测量记录（不动核心生产表）。
- **前置输入**：合成测试图与本地假 OpenAI 端点（随时可先做）；实测签收需获准的 5090D2 `WeVisOne-VL-4B` 端点地址、模型/vLLM 版本与 6–10 张授权真实无人机帧（覆盖单小目标、多目标、清晰阴性、平场极小目标、暗光、相似连帧）。
- **交付与验收**：
  1. 先交合成夹具（覆盖正常阳性、明确阴性、漏答、`finish_reason=length/content_filter`、非法/被滤框与切片偏移）；
  2. 获准实测后，输出版本/参数清单、脱敏原始响应、锁定的 `wevisone_token` 解析规则、**坏帧过滤局部对比度阈值对照**（真黑帧拦截率 vs 平场极小目标不误杀）、`batch_size` 与整图/`2×2`/`3×3` 召回对比、开启 vLLM APC 的整帧完成速率（帧/分、P95）与网络带宽；
  3. **停线规则**：若实测无法确认协议具备逐类明确阴性能力，保持 `UNJUDGED` 保守口径，不提前签收严格包直训承诺；未拿到真实 5090D2 访问前仅交付夹具，阶段 0 保持未签收。

### 工单 3：CVAT 最小往返样包（`M0-02`）
- **领取时机**：可立即与工单 2、工单 4 并行。
- **改动范围**：仅限 `scripts/phase0_verify_cvat_pack.py`（及可被阶段 2 `export/` 直接复用的 COCO/YOLO 最小写入契约）、样包夹具与验收记录。
- **前置输入**：v1.2 坐标基准与双格式约定；实测签收需目标 CVAT 版本及可用测试项目。
- **交付与验收**：
  1. 用合成小图生成包含「同名不同目录视频唯一文件名、中文类名、0 命中类别、单图多类多框、完整帧与缺标帧」的最小样包；
  2. 产出 `annotations_coco.json`（先建图像任务再上传标注）、`yolo/` 与 `cvat_yolo_ultralytics.zip`（明确 `data.yaml` 相对路径、0-based 类索引与 `class_map.json`）；
  3. 在目标 CVAT 实例完成导入 → 再导出往返，逐图核对文件名关联、类别 ID、框数与约定像素容差（≤ 1px）；未接入目标实例前仅交付包与静态校验，阶段 0 保持未签收；签收后冻结 `M9-06` 生产导出布局。

### 工单 4：Ubuntu 骨架、正式 9 表迁移、CSRF 与双击启动器（`M1-01/02/03/04/05/06`）
- **领取时机**：工单 1（v1.2）推送后立即领取，与工单 2、3 并行。
- **改动范围**：`pyproject.toml`、`.gitattributes`（强制 `*.sh`/`*.desktop`/`*.py` 为 LF）、`src/frame_labeler/config.py`、`db/connection.py`、`db/migrations.py`（**直接落地正式 9 表 `v1` 原子迁移，不做临时测试表返工**）、`security/csrf.py`、`scheduler/recovery.py`、`api/app.py`、`api/routes/system.py`、`web/js/api.js`（自动附带 `X-Requested-With: frame-labeler`）、最小健康/状态页、`scripts/install_ubuntu.sh`、`scripts/launch_frame_labeler.sh` 及对应单测。
- **验收标准**：
  1. 跨平台单测覆盖 `C-13`（原子迁移、半途失败回滚、高版本拒启、9 表外键）、`C-15`（启动双向对账与重启暂停）、`C-16`（同源 CSRF 403）；
  2. Ubuntu 24.04（并补验 22.04）净机实测：缺依赖提示、`HOST=127.0.0.1` 与指定单网卡 IP 绑定复用、并发双击失锁等待就绪仅 1 实例、端口冲突弹窗、Web 优雅停服并可再次启动。

### 工单 5：假端点最小纵向闭环（首个可运行切片）
- **领取时机**：工单 4 通过后领取，复用工单 2 合成解析夹具。
- **改动范围**：打通最小纵向链路——白名单视频校验、单视频均匀抽帧（烘焙旋转 + 实测宽高）、单活任务状态机、全路径 CAS 调度器（支持故障接管与模拟迟到回调）、最小复核预览页（SVG 带框 + 逐类 1/0/空展示）及验证用 CSV/JSON 夹具输出。
- **首个本机闭环验收场景**：
  `双击启动 → 白名单内合成短片 → 抽帧记录实测尺寸 → 本地假端点（含 1 明显阳性、1 明确阴性、1 仅过滤框/未判类，并注入 1 次节点故障接管 + 原请求迟到回调）→ 全路径 CAS 写入 SQLite → 中途停止再继续（已提交不重跑、未提交完成）→ 页面按落盘坐标正确渲染框与逐类 1/0/空`，同时核对无故障样例的估算、落库 `batch_plan` 与假端点实收基础请求数 100% 一致。

---

## 4. 阶段 1 后续波次与阶段 2 展开节奏

在 **工单 5（假端点闭环）通过** 后，阶段 1 拆为两波推进，避免大锅烩：

1. **Wave 1B（优先交付可交互工具，尽早对接 5090D2）**：
   - 完整 `M2`（设置页、白名单目录树、端点 CRUD、`secrets.py` 强绑定 fail-closed、软退役、连通测试）
   - 完整 `M3`（200+ 对象库 CRUD 与 UTF-8 CSV/TXT 批量导入导出）
   - 完整 **`M4` 独立模型测试台**（单图 EXIF 烘焙、短视频抽帧、自由提示词与目标识别模拟、多节点并发并排对比、共享节点限流与会话保护清理）
2. **Wave 1C（全量批处理与高并发引擎）**：
   - 完整 `M5`（SHA-256 视频去重、抽帧前/后换源双核验、含局部对比度的黑帧过滤、64 位 dHash 任务/全局去重）
   - 完整 `M6`（`2×2`/`3×3` 切片局部先裁剪逆映射、完整护栏、跨块 NMS 同步重算、接通阶段 0 锁定的真实 `wevisone_token` 解析器）
   - 完整 `M7`（200+ 按组分批与请求量估算、5–10 帧任务内小样试测、多节点亲和真并发、冷却代次与半开探测、低磁盘/`ENOSPC` 容错、停稳态追加/重跑与 SSE 监控面板）
3. **阶段 2（Wave 1C 与 `M0-02` 签收后细化拆单）**：
   - 并行推进 `M8`（网格/大图复核、多维筛选、快捷键删帧撤销、带 `expected_revision` 409 校验）与 `M9`（任务导出删除保护、流式单读快照、CVAT 预标注 + `incomplete_review.csv` / 模型全覆盖严格包、复用 `M0-02` 的 COCO 1.0 + `yolo/` + `cvat_yolo_ultralytics.zip`）；
   - 最终由 `M10-02` 在真实无人机视频与目标 CVAT 上完成端到端往返验收。

---

## 5. 待取证外部依赖与发布门槛（UNVERIFIED 追踪）

| 外部依赖 / 门槛 | 当前状态 | 放行前提与所需证据 |
|---|---|---|
| **5090D2 `WeVisOne-VL-4B` 真实协议与容量** | `UNVERIFIED` | 真实模型与 vLLM 版本、授权小样实测响应与夹具、坏帧过滤对照、整帧完成速率（帧/分、P95）与网络带宽基线（`M0-01`） |
| **目标 CVAT 实例导入往返** | `UNVERIFIED` | 目标 CVAT 版本、测试项目内 COCO 1.0 单 JSON 与 `cvat_yolo_ultralytics.zip` 导入再导出逐图核对记录（`M0-02` & `M10-02`） |
| **Ubuntu 22.04 / 24.04 双净机启动与 LAN 开放** | `UNVERIFIED` | 两套 LTS 净机安装、双击单实例、端口冲突与停服记录；若开放局域网浏览器访问，需另附绑定受控网卡 IP + `ufw` 限制普通办公网不可达、受信端可用与跨站 `403` 实测证据 |
| **模型全覆盖严格包边界** | 策略已定，待实测复核 | 严格包仅证明所选类别 × 计划视图的模型覆盖完整性（零 `UNJUDGED`/零 `FILTERED_ONLY`）；实际用于全标训练前仍须由操作员确认人工复核或下游 CVAT 精修已完成 |
