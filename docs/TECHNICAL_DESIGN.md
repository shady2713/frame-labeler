# frame-labeler 详细技术方案（v1.1 对应设计）

> 本文档基于权威需求规格 [REQUIREMENTS.md](./REQUIREMENTS.md)（v1.1）编制，定义工程目录、系统架构、SQLite 9 表 Schema 与事务模型、预处理流水线、多端点按帧亲和并发调度器、解析器与护栏、模型测试台、双模式 CVAT 导出、HTTP API 契约、轻量前端结构及 Ubuntu 桌面启动器实现细节。

---

## 1. 技术栈与运行约束

### 1.1 技术选型（单进程零重型依赖）

| 层次 | 选型 | 版本约束与理由 |
|---|---|---|
| 运行环境 | Ubuntu 22.04 / 24.04 LTS | 仅支持 Linux，利用原生 `flock`、同盘硬链接、`.desktop` 桌面入口 |
| Python | Python 3.10 – 3.12 | 兼容 Ubuntu 22.04 默认 3.10 与 24.04 默认 3.12（禁用 3.11+ 独占语法如 `datetime.UTC` / `TaskGroup`） |
| Web 框架 | FastAPI + Uvicorn | 异步 HTTP 服务、OpenAPI Schema 自动生成、SSE 进度推送、静态资源托管 |
| 数据存储 | 内置 `sqlite3`（WAL 模式） | 零外部数据库进程，通过 `BEGIN IMMEDIATE` 序列化写入保障并发幂等 |
| 视频处理 | 系统 `ffmpeg` / `ffprobe` | 子进程异步调用，支持旋转烘焙、精确流选择与 PTS 读取 |
| 图像处理 | Pillow | 落盘 JPEG 实测尺寸、灰度均值/方差、64 位 dHash、切块裁剪与按需缩放 |
| HTTP 客户端 | `httpx.AsyncClient` | 连接池复用、独立超时控制、高并发调用多 OpenAI 兼容端点 |
| Web 前端 | 原生 HTML5 + CSS3 + ES Modules | 零 Node/Webpack/Vite 构建链路，SVG 矢量叠加画框，纯文本转义防 XSS |
| 测试框架 | `pytest` + `pytest-asyncio` + `httpx` | 覆盖核心算法、SQLite 租约幂等、故障转移、导出与 CVAT 契约校验 |

### 1.2 进程与并发模型

- **单进程单事件循环**：Uvicorn 单 worker（`--workers 1`）运行，内存态调度器与 SQLite 写锁天然一致，无跨进程状态同步开销。
- **异步 I/O 与阻塞卸载分层**：
  - OpenAI 推理请求：`httpx.AsyncClient` 在事件循环内并发执行；
  - `ffmpeg` / `ffprobe`：`asyncio.create_subprocess_exec` 异步执行，按单帧超时终止子进程；
  - Pillow 图像计算（坏帧检测、dHash、切片 JPEG 编码）与文件 SHA-256：通过有限线程池（`ThreadPoolExecutor`，默认 `min(8, os.cpu_count())`）执行，避免阻塞事件循环；
  - SQLite 写入：通过单写者串行化执行器（`threading.RLock` + `BEGIN IMMEDIATE`）执行，读操作使用 WAL 独立只读连接，消除读写互锁与 `SQLITE_BUSY` 升级死锁。

---

## 2. 工程目录结构

```text
frame-labeler/
├── pyproject.toml                  # 依赖声明、pytest/ruff 配置
├── README.md
├── docs/
│   ├── REQUIREMENTS.md             # 需求规格（v1.1，唯一权威）
│   ├── TECHNICAL_DESIGN.md         # 详细技术方案（本文档）
│   └── FEATURE_LIST.md             # 详细功能单与验收清单
├── scripts/
│   ├── install_ubuntu.sh           # 一次性安装脚本（环境检查、venv、桌面图标）
│   ├── launch_frame_labeler.sh     # .desktop 入口脚本（flock 锁、健康检查、弹窗）
│   ├── phase0_probe_model.py       # 阶段 0：WeVisOne-VL-4B 接口/语法/吞吐摸底脚本
│   └── phase0_verify_cvat_pack.py  # 阶段 0：最小 COCO 1.0 / YOLO 样包生成与结构自检
├── src/
│   └── frame_labeler/
│       ├── __init__.py
│       ├── __main__.py             # CLI/服务入口（python -m frame_labeler）
│       ├── config.py               # 运行时路径、端口、环境变量、默认阈值常量
│       ├── db/
│       │   ├── connection.py       # SQLite WAL 连接管理、单写者 BEGIN IMMEDIATE 事务
│       │   ├── migrations.py       # PRAGMA user_version 版本化迁移（9 张核心表）
│       │   └── repositories.py     # 分域数据访问（设置/端点/对象/任务/帧/批次/导出快照）
│       ├── security/
│       │   ├── paths.py            # 目录白名单、realpath 解析、符号链接与穿越拦截
│       │   └── secrets.py          # secrets.json 0600 原子读写、base_url 变更清钥、日志脱敏
│       ├── media/
│       │   ├── video_probe.py      # ffprobe 流筛选、SHA-256、抽样换源校验
│       │   ├── extractor.py        # 均匀抽帧、旋转烘焙、PTS 解析、tmp 原子落盘
│       │   ├── filters.py          # 黑帧/纯色坏帧检测、64 位 dHash 与任务/全局去重
│       │   └── tiling.py           # FULL/2x2/3x3 切片网格、重叠计算、逆映射与跨块 NMS
│       ├── inference/
│       │   ├── openai_client.py    # 标准 OpenAI Vision HTTP 客户端、图在前载荷构造、连通测试
│       │   ├── prompts.py          # 框检测/纯分类系统提示词与对象批次提示词构造
│       │   ├── parsers/
│       │   │   ├── base.py         # 解析器协议与结构化解析结果定义
│       │   │   ├── wevisone.py     # wevisone_token 坐标 token 解析器（阶段 0 锁定语法）
│       │   │   ├── json_bbox.py    # 标准 JSON 框坐标解析器
│       │   │   └── json_cls.py     # 纯分类严格布尔 JSON 解析器
│       │   └── guardrails.py       # 坐标边界裁剪、满图/过小/非法/未知类过滤护栏
│       ├── scheduler/
│       │   ├── batching.py         # 200+ 目标确定性分批、请求量估算、追加批次与修订推进
│       │   ├── engine.py           # 单任务主状态机（预处理 -> 推理调度 -> 暂停/恢复）
│       │   ├── dispatcher.py       # 多端点按帧/视图亲和租约调度、冷却熔断、故障接管
│       │   └── recovery.py         # 服务启动对账（tmp/playground_tmp 清理、中断租约回退）
│       ├── playground/
│       │   └── service.py          # 模型测试台独立会话管理、上传抽帧、多节点并排并发测试
│       ├── export/
│       │   ├── planner.py          # 单读事务快照锁定、双模式筛选、按视频哈希 8:2 划分
│       │   ├── writers.py          # images 硬链接/复制、labels/sources/incomplete CSV、class_map、README
│       │   ├── coco.py             # COCO 1.0 JSON 生成与自检
│       │   └── yolo.py             # Ultralytics YOLO Detection 1.0 目录与 data.yaml 生成
│       ├── api/
│       │   ├── app.py              # FastAPI 装配、生命周期钩子、统一错误处理、静态托管
│       │   ├── schemas.py          # Pydantic 请求/响应模型
│       │   └── routes/
│       │       ├── system.py       # 健康检查、服务状态、磁盘监控、优雅停止
│       │       ├── settings.py     # 全局设置、目录白名单、目录树浏览
│       │       ├── endpoints.py    # 模型节点 CRUD、连通测试
│       │       ├── targets.py      # 对象库 CRUD、CSV/TXT 批量导入导出
│       │       ├── playground.py   # 模型测试台上传、运行、结果图访问与清理
│       │       ├── tasks.py        # 请求量预估、小样试测、任务 CRUD、控制与 SSE 监控
│       │       ├── review.py       # 复核列表筛选、帧详情/原图访问、单帧/批量删帧与撤销
│       │       └── exports.py      # 导出触发、导出历史列表、导出摘要查看
│       └── web/                    # 轻量原生前端（零构建）
│           ├── index.html
│           ├── styles/
│           │   └── app.css
│           └── js/
│               ├── main.js         # Hash 路由与全局状态/错误提示
│               ├── api.js          # Fetch 封装与 SSE 订阅
│               ├── components/
│               │   ├── bbox_viewer.js   # SVG 矢量叠加画框组件（1:1 落盘坐标基准）
│               │   ├── dir_picker.js    # 服务器目录树多选器
│               │   └── toast.js         # 通知与确认弹窗
│               └── pages/
│                   ├── settings.js      # 设置页
│                   ├── targets.js       # 对象库页
│                   ├── playground.js    # 模型测试台页
│                   ├── tasks.js         # 任务与试测页
│                   └── workspace.js     # 进度、复核与导出页
└── tests/
    ├── unit/                       # 算法、安全、解析、护栏、调度幂等、导出契约单测
    └── integration/                # 端到端 mock OpenAI 服务与真实 ffmpeg 合成视频闭环测试
```

---

## 3. 数据存储与 SQLite 9 表架构

### 3.1 数据目录布局与文件权限

```text
<data_dir>/
├── db.sqlite               # 主数据库（WAL 模式）
├── db.sqlite-wal / -shm    # WAL 运行期文件
├── secrets.json            # 权限 0600，仅存 {"endpoints": {"<id>": "<api_key>"}}
├── frame-labeler.lock      # flock 单实例锁文件
├── logs/
│   └── server.log          # 按大小轮转的服务日志（经脱敏过滤器过滤密钥）
├── frames/<task_id>/       # 不可变保留帧（权限 0444，文件名 <sha8>_<frame_id>_t<ms>.jpg）
├── tmp/                    # 抽帧暂存目录（启动对账清空）
├── playground_tmp/         # 测试台上传与抽帧临时目录（启动清空 + 定时过期清理）
└── exports/
    ├── .staging-<id>/      # 导出构建暂存目录（启动对账清理残留）
    └── export-<ts>-<id>/   # 原子发布后的正式导出目录
```

**硬链接权限约束**：由于导出目录 `images/` 与 `yolo/images/` 会通过 `os.link` 硬链接到 `frames/<task_id>/*.jpg`，硬链接共享同一 inode。因此保留帧在 `os.replace` 落盘后即设为只读 `0o444`，导出阶段不再修改图片权限，仅将导出元数据文件设为 `0o444`，导出目录保持 `0o755` 以便用户日常归档或删除旧导出包。

### 3.2 SQLite 运行参数与事务规范

- **连接初始化 PRAGMA**：
  - `PRAGMA journal_mode = WAL;`
  - `PRAGMA synchronous = NORMAL;`
  - `PRAGMA foreign_keys = ON;`
  - `PRAGMA busy_timeout = 10000;`
  - `PRAGMA temp_store = MEMORY;`
- **版本化迁移**：使用 `PRAGMA user_version` 管理单一迁移序列（当前 `v1`），不额外增加非规格元数据表，严格保持核心表为 9 张。
- **单写者与快照读**：
  - 所有写操作经 `Database.write_tx()` 获取进程内写锁并开启 `BEGIN IMMEDIATE`，避免并发事务从读升级写导致的瞬时 `SQLITE_BUSY`；
  - 导出和复杂查询经 `Database.read_snapshot()` 打开独立连接并执行 `BEGIN DEFERRED` 后立即执行首条查询，在 WAL 下获得全事务一致的只读时间点快照。
- **时间格式**：所有时间戳列采用 UTC ISO-8601 字符串（`YYYY-MM-DDTHH:MM:SS.ffffffZ`）。

### 3.3 核心 9 表 DDL 设计

#### 1. `settings`（全局配置键值表）

```sql
CREATE TABLE settings (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
```

预置键清单：
- `allowed_video_roots`: `list[str]`（默认 `[]`，空时拒绝一切目录访问）
- `min_free_disk_gb`: `float`（默认 `10.0`）
- `default_frame_interval_sec`: `float`（默认 `2.0`，范围 `1.0 - 3600.0`）
- `blank_filter`: `{"enabled": true, "preset": "standard", "solid_std_max": 6.0, "black_mean_max": 15.0, "black_std_max": 12.0, "white_mean_min": 245.0, "white_std_max": 12.0, "version": "blank-v1"}`
- `dedup`: `{"enabled": true, "scope": "TASK", "preset": "standard", "max_hamming": 6, "version": "dhash64-v1"}`
- `inference_defaults`: `{"batch_size": 8, "tile_mode": "FULL", "tile_overlap": 0.15, "nms_iou": 0.50, "min_box_px": 8, "max_box_coverage": 0.95, "full_tile_coverage": 0.95, "max_retries": 2, "endpoint_cooldown_sec": 60}`

#### 2. `endpoints`（OpenAI 模型节点元数据，严禁存明文密钥）

```sql
CREATE TABLE endpoints (
    endpoint_id     TEXT PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    base_url        TEXT NOT NULL,
    model           TEXT NOT NULL,
    mode            TEXT NOT NULL CHECK (mode IN ('DETECTION', 'CLASSIFICATION')),
    parser_profile  TEXT NOT NULL,
    max_concurrency INTEGER NOT NULL DEFAULT 4 CHECK (max_concurrency >= 1 AND max_concurrency <= 128),
    timeout_sec     INTEGER NOT NULL DEFAULT 60 CHECK (timeout_sec >= 5 AND timeout_sec <= 600),
    max_image_edge  INTEGER NOT NULL DEFAULT 0 CHECK (max_image_edge >= 0),
    enabled         INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
```

#### 3. `targets`（200+ 目标对象库）

```sql
CREATE TABLE targets (
    target_id    TEXT PRIMARY KEY,
    name         TEXT NOT NULL UNIQUE,
    group_name   TEXT NOT NULL DEFAULT '默认分组',
    description  TEXT NOT NULL DEFAULT '',
    archived     INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE INDEX idx_targets_group_archived ON targets (archived, group_name, name);
```

#### 4. `tasks`（任务主表与冻结快照）

```sql
CREATE TABLE tasks (
    task_id               TEXT PRIMARY KEY,
    name                  TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN (
                              'QUEUED', 'PREPROCESSING', 'RUNNING', 'PAUSED',
                              'COMPLETED', 'COMPLETED_WITH_FAILURES', 'CANCELLED', 'FAILED'
                          )),
    snapshot_json         TEXT NOT NULL,  -- 冻结目标清单、批次定义、抽帧/过滤/去重/切片/护栏参数
    endpoint_ids_json     TEXT NOT NULL,  -- 选中节点 ID 列表
    allow_mixed_endpoints INTEGER NOT NULL DEFAULT 0 CHECK (allow_mixed_endpoints IN (0, 1)),
    estimated_requests    INTEGER NOT NULL DEFAULT 0,
    pause_reason          TEXT,
    error_message         TEXT,
    created_at            TEXT NOT NULL,
    started_at            TEXT,
    completed_at          TEXT,
    updated_at            TEXT NOT NULL
);

CREATE INDEX idx_tasks_status_created ON tasks (status, created_at DESC);
```

`snapshot_json` 结构约定：
```json
{
  "schema_version": 1,
  "mode": "DETECTION",
  "parser_profile": "wevisone_token",
  "frame_interval_sec": 2.0,
  "tile_mode": "GRID_2X2",
  "tile_overlap": 0.15,
  "batch_size": 8,
  "blank_filter": { "...": "..." },
  "dedup": { "enabled": true, "scope": "TASK", "max_hamming": 6, "version": "dhash64-v1" },
  "guardrails": { "min_box_px": 8, "max_box_coverage": 0.95, "full_tile_coverage": 0.95, "nms_iou": 0.50 },
  "targets": [
    { "target_id": "t_001", "name": "挖掘机", "group_name": "工程机械", "description": "excavator" }
  ],
  "batch_plan": [
    { "batch_index": 0, "group_name": "工程机械", "target_ids": ["t_001", "t_002"] }
  ]
}
```

#### 5. `videos`（任务视频清单）

```sql
CREATE TABLE videos (
    video_id           TEXT PRIMARY KEY,
    task_id            TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    sort_order         INTEGER NOT NULL,
    source_path        TEXT NOT NULL,
    file_size_bytes    INTEGER,
    mtime_ns           INTEGER,
    sha256             TEXT,
    sample_sha256      TEXT,  -- 首/中/尾各 64KB 抽样哈希，断点续跑快速验源
    stream_index       INTEGER,
    duration_ms        INTEGER,
    raw_width          INTEGER,
    raw_height         INTEGER,
    fps                REAL,
    rotation_deg       INTEGER DEFAULT 0,
    status             TEXT NOT NULL CHECK (status IN (
                           'PENDING', 'PROBING', 'EXTRACTING', 'DONE',
                           'DUPLICATE_VIDEO', 'PROBE_FAILED', 'SOURCE_CHANGED', 'ERROR'
                       )),
    failed_frame_count INTEGER NOT NULL DEFAULT 0,
    error_message      TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE INDEX idx_videos_task_order ON videos (task_id, sort_order);
CREATE INDEX idx_videos_task_sha ON videos (task_id, sha256);
```

#### 6. `frames`（抽帧与预处理、复核状态表）

```sql
CREATE TABLE frames (
    frame_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id               TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    video_id              TEXT NOT NULL REFERENCES videos(video_id) ON DELETE CASCADE,
    frame_index_in_video  INTEGER NOT NULL,
    file_name             TEXT NOT NULL UNIQUE,  -- <video_sha256[:8]>_<frame_id>_t<target_t_ms>.jpg
    target_t_ms           INTEGER NOT NULL,
    actual_pts_ms         INTEGER,
    width                 INTEGER,               -- 落盘 JPEG 实测宽（唯一坐标基准）
    height                INTEGER,               -- 落盘 JPEG 实测高（唯一坐标基准）
    luma_mean             REAL,
    luma_std              REAL,
    blank_filter_version  TEXT,
    dhash                 TEXT,                  -- 16 位十六进制（64 位感知哈希）
    duplicate_of          INTEGER REFERENCES frames(frame_id),
    dhash_distance        INTEGER,
    dedup_version         TEXT,
    preprocess_status     TEXT NOT NULL CHECK (preprocess_status IN (
                              'PENDING', 'RETAINED', 'SKIPPED_BLANK', 'DUPLICATE', 'EXTRACT_FAILED'
                          )),
    inference_status      TEXT NOT NULL DEFAULT 'PENDING' CHECK (inference_status IN (
                              'PENDING', 'RUNNING', 'COMPLETE', 'PARTIAL_FAILED'
                          )),
    result_revision       INTEGER NOT NULL DEFAULT 1,
    has_partial_coverage  INTEGER NOT NULL DEFAULT 0 CHECK (has_partial_coverage IN (0, 1)),
    hit_target_count      INTEGER NOT NULL DEFAULT 0,
    deleted_by_user       INTEGER NOT NULL DEFAULT 0 CHECK (deleted_by_user IN (0, 1)),
    deleted_at            TEXT,
    reviewed_revision     INTEGER,
    reviewed_at           TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    UNIQUE (video_id, frame_index_in_video)
);

CREATE INDEX idx_frames_task_preprocess ON frames (task_id, preprocess_status, frame_id);
CREATE INDEX idx_frames_task_review ON frames (task_id, preprocess_status, inference_status, deleted_by_user, frame_id);
CREATE INDEX idx_frames_dhash_global ON frames (preprocess_status, deleted_by_user, dhash);
```

> 说明：`file_name` 在插入 `PENDING` 行获得自增 `frame_id` 后即按 `<sha8>_<frame_id>_t<target_t_ms>.jpg` 确定（或使用两步插入：先以临时占位 `pending-<uuid>` 拿到 `frame_id`，同事务内立即更新为最终 `file_name`），保证全局唯一且零冲突。

#### 7. `frame_batches`（最小调度单元与租约控制表）

```sql
CREATE TABLE frame_batches (
    batch_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id               TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    frame_id              INTEGER NOT NULL REFERENCES frames(frame_id) ON DELETE CASCADE,
    tile_index            INTEGER NOT NULL,
    batch_index           INTEGER NOT NULL,
    target_ids_json       TEXT NOT NULL,
    result_revision       INTEGER NOT NULL DEFAULT 1,
    is_active             INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    lease_version         INTEGER NOT NULL DEFAULT 0,
    attempt_id            TEXT,
    endpoint_id           TEXT REFERENCES endpoints(endpoint_id) ON DELETE SET NULL,
    actual_model          TEXT,
    actual_parser_profile TEXT,
    status                TEXT NOT NULL CHECK (status IN (
                              'PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'SUPERSEDED'
                          )),
    retry_count           INTEGER NOT NULL DEFAULT 0,
    latency_ms            INTEGER,
    prompt_tokens         INTEGER,
    completion_tokens     INTEGER,
    raw_response_excerpt  TEXT,
    error_code            TEXT,
    error_message         TEXT,
    leased_at             TEXT,
    finished_at           TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    UNIQUE (task_id, frame_id, tile_index, batch_index, result_revision)
);

CREATE UNIQUE INDEX uq_batches_one_active
    ON frame_batches (task_id, frame_id, tile_index, batch_index)
    WHERE is_active = 1;
CREATE INDEX idx_batches_dispatch ON frame_batches (task_id, is_active, status, frame_id, tile_index, batch_index);
CREATE INDEX idx_batches_frame_active ON frame_batches (frame_id, is_active, status);
CREATE INDEX idx_batches_endpoint ON frame_batches (task_id, is_active, endpoint_id, status);
```

#### 8. `target_view_judgments`（逐目标逐视图严格三态判定表）

```sql
CREATE TABLE target_view_judgments (
    judgment_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    frame_id        INTEGER NOT NULL REFERENCES frames(frame_id) ON DELETE CASCADE,
    tile_index      INTEGER NOT NULL,
    target_id       TEXT NOT NULL,
    batch_id        INTEGER NOT NULL REFERENCES frame_batches(batch_id) ON DELETE CASCADE,
    result_revision INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('POSITIVE', 'NEGATIVE', 'UNJUDGED')),
    reason          TEXT,   -- 如 FILTERED_ONLY:TOO_SMALL / PARSE_ERROR / TIMEOUT / TRUNCATED
    created_at      TEXT NOT NULL,
    UNIQUE (batch_id, target_id)
);

CREATE INDEX idx_judgments_frame_target ON target_view_judgments (frame_id, target_id, status);
CREATE INDEX idx_judgments_task_target ON target_view_judgments (task_id, target_id, status, frame_id);
```

#### 9. `detections`（落盘像素坐标检测框表）

```sql
CREATE TABLE detections (
    detection_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id           TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    frame_id          INTEGER NOT NULL REFERENCES frames(frame_id) ON DELETE CASCADE,
    tile_index        INTEGER NOT NULL,
    batch_id          INTEGER NOT NULL REFERENCES frame_batches(batch_id) ON DELETE CASCADE,
    result_revision   INTEGER NOT NULL,
    target_id         TEXT NOT NULL,
    x                 REAL NOT NULL,  -- 落盘 JPEG 左上角绝对像素坐标
    y                 REAL NOT NULL,
    w                 REAL NOT NULL,
    h                 REAL NOT NULL,
    confidence        REAL,
    touches_tile_edge INTEGER NOT NULL DEFAULT 0 CHECK (touches_tile_edge IN (0, 1)),
    filtered_reason   TEXT,           -- NULL 为护栏通过；否则 INVALID_COORDS / FULL_IMAGE_BOX / FULL_TILE_BOX / TOO_SMALL / UNKNOWN_TARGET
    suppressed_by     INTEGER REFERENCES detections(detection_id) ON DELETE SET NULL,
    endpoint_id       TEXT REFERENCES endpoints(endpoint_id) ON DELETE SET NULL,
    created_at        TEXT NOT NULL
);

CREATE INDEX idx_detections_frame_active ON detections (frame_id, target_id, filtered_reason, suppressed_by);
CREATE INDEX idx_detections_batch ON detections (batch_id);
```

---

## 4. 核心子系统详细设计

### 4.1 路径白名单与密钥隔离（`security/`）

1. **路径白名单校验（`paths.py`）**：
   - 从 `settings.allowed_video_roots` 读取根目录列表；列表为空时直接返回 `403 FORBIDDEN`（拒绝任何目录浏览或任务创建）。
   - 对所有输入路径先执行 `os.path.realpath(path)` 展开全部符号链接与 `..` 段，再校验 `os.path.commonpath([real_path, real_root]) == real_root`；
   - 目录递归扫描时关闭隐式循环跟随，并对每个发现的视频文件再次做 `realpath` 白名单校验及扩展名白名单校验（`.mp4/.mov/.mkv/.avi/.webm/.m4v`，忽略大小写）。
2. **密钥存储与防护（`secrets.py`）**：
   - `secrets.json` 写入采用「写同目录 `.secrets.tmp`（`os.open(..., mode=0o600)`）→ `fsync` → `os.replace`」原子替换；
   - 更新端点时若检测到新旧 `base_url`（去除尾部斜杠标准化比较）不一致，强制删除该 `endpoint_id` 原密钥（若本次请求显式提供新 `api_key` 则写入新密钥，否则置空）；
   - API 层仅返回 `has_api_key: bool`，绝不回传明文；日志系统挂载 `SecretScrubFilter`，自动屏蔽 `Authorization` 请求头及已知密钥串。

### 4.2 视频探测、抽帧、坏帧过滤与 dHash 去重（`media/`）

```mermaid
flowchart LR
  V["原视频只读输入"] --> H["SHA-256 视频去重 + 换源检验"]
  H --> P["ffprobe 选主视频流（排除 attached_pic）"]
  P --> E["ffmpeg 均匀抽帧（烘焙旋转 + -map_metadata -1）"]
  E --> T["tmp/ 暂存 + Pillow 实测 W/H"]
  T --> B{"黑帧/纯色坏帧?"}
  B -->|是| B1["记 SKIPPED_BLANK + 指标，删 tmp 图"]
  B -->|否| D{"64 位 dHash 重复?"}
  D -->|是| D1["记 DUPLICATE + duplicate_of，删 tmp 图"]
  D -->|否| R["os.replace 到 frames/task_id（0444 不可变）+ 记 RETAINED"]
```

1. **视频探测与换源保护**：
   - 流选择：调用 `ffprobe -v error -print_format json -show_format -show_streams <path>`，选取首个 `codec_type == "video"` 且 `disposition.attached_pic != 1` 的流索引，提取 `duration`、原始宽高、平均帧率与旋转角（兼容 `tags.rotate` 与 `side_data_list` 中的 `Display Matrix`）。失败记 `PROBE_FAILED` 并跳过，不阻断同任务其他视频。
   - 视频去重：首次入队按流式分块（1 MB chunk）计算完整 `sha256` 与 `sample_sha256`（文件首/中/尾各 64 KB 哈希）。若同任务内已存在相同 `sha256` 视频，记 `DUPLICATE_VIDEO` 并提示。
   - 断点续跑验源：重新打开视频抽剩余帧前，先核验白名单、`file_size_bytes` 与 `sample_sha256`（若 `mtime_ns` 变动则补算全量 `sha256`）；任何不符立即将视频标为 `SOURCE_CHANGED` 并中止该视频后续抽帧。
2. **均匀抽帧与唯一坐标基准**：
   - 目标帧数：`count = max(1, math.floor(duration_sec / frame_interval_sec))`；
   - 第 `i` 帧（`0 <= i < count`）采样点：`target_t_sec = duration_sec * (i + 0.5) / count`，`target_t_ms = round(target_t_sec * 1000)`；
   - 命令：
     ```text
     ffmpeg -nostdin -hide_banner -loglevel info \
       -ss <target_t_sec> -i <video_path> \
       -map 0:<stream_index> -frames:v 1 -q:v 2 \
       -copyts -vf showinfo -map_metadata -1 -y <tmp_jpg_path>
     ```
     - 默认启用 `-autorotate` 将旋转元数据烘焙为正立像素；`-map_metadata -1` 清除可能残留的 EXIF Orientation 标签，避免浏览器、Pillow、CVAT 对方向理解不一致；
     - 从 `showinfo` 输出解析 `pts_time` 得到 `actual_pts_ms`（解析不到时置 `NULL` 并在日志告警，不影响 `target_t_ms`）；
     - 单帧子进程超时（默认 30 秒）杀死进程记 `EXTRACT_FAILED`；同一视频累计 3 帧失败，将该视频置为 `ERROR` 并继续处理下一视频。
   - 打开 `<tmp_jpg_path>` 校验非空且 Pillow 可完整解码（`img.load()`），记录实测 `(width, height)` 为该帧全生命周期**唯一坐标基准**。
3. **黑帧与纯色坏帧硬过滤**：
   - 将解码图像缩放至最大边长 `320px`（`BILINEAR`）转灰度 `L`，计算全局均值 `luma_mean` 与标准差 `luma_std`（速度 < 5ms/帧，4K 原图无瓶颈）；
   - 命中任一条件即判为 `SKIPPED_BLANK`：
     - 纯色/平场丢帧：`luma_std <= solid_std_max`（标准预设 `6.0`）；
     - 暗黑低对比坏帧：`luma_mean <= black_mean_max`（`15.0`）且 `luma_std <= black_std_max`（`12.0`）；
     - 过曝纯白坏帧：`luma_mean >= white_mean_min`（`245.0`）且 `luma_std <= white_std_max`（`12.0`）；
   - 命中时写库保留 `luma_mean`、`luma_std`、`blank_filter_version`，随即删除 `<tmp_jpg_path>`，不生成任何 `frame_batches`。
4. **64 位 dHash 画面去重**：
   - 确定性遍历顺序：按 `videos.sort_order ASC, frame_index_in_video ASC` 串行执行去重比对（可并行抽帧与计算哈希，但按确定性序号顺序提交去重判定，保证重复跑结果完全一致）；
   - 计算方式：转灰度 `L` → `resize((9, 8), LANCZOS)` → 逐行比较 `px[x, y] > px[x+1, y]` 生成 64 位整数，转 16 位小写十六进制存入 `frames.dhash`；
   - 比对索引：
     - `scope == "TASK"`（默认）：仅加载当前任务已保留帧的 `(frame_id, dhash_int)`；
     - `scope == "GLOBAL"`：加载全库 `preprocess_status = 'RETAINED' AND deleted_by_user = 0` 的历史保留帧 + 当前任务已保留帧；
     - 加速策略：当 `max_hamming <= 7` 时使用 8 字节（8 × 8-bit）精确鸽巢桶索引（汉明距离 ≤ 7 必然至少有 1 字节完全相同），候选集内精确计算 `(h ^ cand).bit_count()`；当 `max_hamming >= 8` 时直接精确扫描；
     - 距离 `<= max_hamming` 记 `DUPLICATE`、`duplicate_of`、`dhash_distance`、`dedup_version` 并删除 `<tmp_jpg_path>`；
   - 保留帧：先将 `<tmp_jpg_path>` 设权限 `0o444`，同盘 `os.replace` 至 `<data_dir>/frames/<task_id>/<file_name>`，随后在单事务内提交 `preprocess_status = 'RETAINED'` 并生成该帧的初始 `frame_batches`。

### 4.3 切片网格、逆坐标变换、防幻觉护栏与跨块 NMS（`media/tiling.py` & `inference/`）

1. **切片网格精确定义**：
   - `FULL`：`cols=1, rows=1`，`tile_index=0`，`rect=(0, 0, W, H)`；
   - `GRID_2X2`（`2×2`，4 视图）或 `GRID_3X3`（`3×3`，9 视图），重叠比例 `r = tile_overlap`（默认 `0.15`，限制 `[0.0, 0.4]`）：
     - 宽：`tile_w = min(W, ceil(W / (cols - (cols - 1) * r)))`，`stride_x = (W - tile_w) / (cols - 1)`；
     - 第 `c` 列：`tx0 = 0 if c == 0 else (W - tile_w if c == cols - 1 else round(c * stride_x))`，`tx1 = min(W, tx0 + tile_w)`；
     - 高方向同理；`tile_index = row * cols + col`。
   - 送图缩放：当端点 `max_image_edge > 0` 且 `max(tw, th) > max_image_edge` 时，等比缩放到 `(sent_w, sent_h)` 再 JPEG 编码为 base64 Data URL 发送。
2. **坐标逆变换与边界校验**：
   - 归一化坐标解析器（如 `0–1000`）：将 `[nx1, ny1, nx2, ny2]` 映射回视图 `local_x = (nx / 1000.0) * tw`；像素坐标解析器按 `local_x = px * (tw / sent_w)` 逆缩放；
   - 叠加切片原点 `(tx0, ty0)` 并严格裁剪到落盘 JPEG 边界 `[0, W] × [0, H]`；
   - 标记 `touches_tile_edge`（仅当 `tile_mode != FULL` 且框紧贴当前切片的**内部拼接边** ≤ 2px 时为 `1`，用于跨块 NMS 优先保留未截断目标）。
3. **程序侧防幻觉护栏（顺序执行）**：
   - 类别不在本批次冻结 `target_ids` 内 → `UNKNOWN_TARGET`；
   - 非有限数、严重越界（如归一化 `< -50` 或 `> 1050`）、反向框（`x2 <= x1` 或 `y2 <= y1`）或裁剪后面积 `<= 0` → `INVALID_COORDS`；
   - `w / W >= max_box_coverage` 且 `h / H >= max_box_coverage`（默认 `0.95`）→ `FULL_IMAGE_BOX`；
   - 切片模式下当 `full_tile_coverage > 0` 且 `w / tw >= full_tile_coverage` 且 `h / th >= full_tile_coverage`（默认 `0.95`，设 `0` 可关闭）→ `FULL_TILE_BOX`；
   - `w < min_box_px` 或 `h < min_box_px`（默认 `8` px）→ `TOO_SMALL`。
   - 被过滤框仍写入 `detections` 并记录 `filtered_reason`（供排查与测试台展示），绝不计为有效正框。
4. **跨块 NMS 合并**：
   - 触发时机：同一帧任一批次成功提交后，在**同一写事务内**对本批次涉及的每个 `target_id`，提取该帧全部活跃批次（`is_active = 1`）下 `filtered_reason IS NULL` 的检测框，先清空这些框的 `suppressed_by`，再按优先级排序执行 IoU 阈值合并（默认 `nms_iou = 0.50`）：
     1. 置信度高者优先（均有 `confidence` 时）；
     2. 未触内部切片边优先（`touches_tile_edge = 0` 优于 `1`）；
     3. 框面积 `w * h` 较大者优先；
     4. 确定性兜底：`tile_index ASC, detection_id ASC`。
   - 被抑制框回写 `suppressed_by = winner.detection_id`，UI 渲染与导出仅读取 `filtered_reason IS NULL AND suppressed_by IS NULL` 的最终有效框。

### 4.4 解析器契约与 `target_view_judgments` 严格三态聚合

1. **不可信输出与截断拦截**：
   - OpenAI 响应必须满足 `HTTP 200`、`choices` 非空且 `finish_reason != "length"`（`length` 表示输出被截断，直接判为 `TRUNCATED` 失败触发重试，绝不将后半段未输出类别误判为阴性）。
2. **可插拔解析器（`inference/parsers/`）**：
   - `wevisone_token`：面向 `WeVisOne-VL-4B` 的坐标 token / 标签输出解析器（确切 token 语法与空结果 `None` 表达在**阶段 0** 实测后锁定并固化到单测夹具）；
   - `json_bbox`：面向通用定位模型（如 Qwen-VL 等）的严格 JSON 数组/对象解析器（支持去 markdown 代码块围栏但严格校验 JSON 语法、字段类型与坐标数组长度 4）；
   - `json_cls`：面向 `CLASSIFICATION` 模式的严格 JSON 对象解析器，要求显式返回批内**每一个目标**的布尔值，漏答任一目标即判批次校验失败。
3. **批内判定写入规则**：
   - **批次成功**：
     - 批内存在 `>= 1` 个有效框（或分类为 `true`）的 `target_id` → `status = 'POSITIVE'`, `reason = NULL`；
     - 批内无有效框、但存在被护栏过滤框的 `target_id` → `status = 'NEGATIVE'`, `reason = 'FILTERED_ONLY:<去重过滤原因列表>'`；
     - 批内完全未检出（且完整响应无截断）的 `target_id` → `status = 'NEGATIVE'`, `reason = NULL`。
   - **批次终态失败**（超过最大自动重试次数，状态置 `FAILED`）：
     - 批内所有 `target_id` 写入 `status = 'UNJUDGED'`, `reason = '<error_code>'`（如 `TIMEOUT` / `HTTP_5XX` / `PARSE_ERROR` / `TRUNCATED`）。
4. **帧级 `(frame_id, target_id)` 确定性聚合公式**：
   对某帧某目标，在所有计划视图 `tile_index ∈ [0, num_tiles - 1]` 中读取活跃批次对应的 `target_view_judgments`：
   - 设 `pos_cnt` = `POSITIVE` 视图数，`neg_cnt` = `NEGATIVE` 视图数，`total_views = num_tiles`；
   - `pos_cnt >= 1` → 帧级判定为 **`PRESENT (1)`**；若 `pos_cnt + neg_cnt < total_views`，则该帧该目标存在覆盖缺口，置帧级 `has_partial_coverage = 1`；
   - `pos_cnt == 0` 且 `neg_cnt == total_views` → 帧级判定为 **`ABSENT (0)`**；
   - 其余情况（无 `POSITIVE` 且存在未执行或 `UNJUDGED` 视图）→ 帧级判定为 **`UNJUDGED`（CSV 留空 `""`）**。

### 4.5 200+ 目标分批、多端点按帧亲和并发与租约幂等（`scheduler/`）

1. **确定性分批与请求量预估（`batching.py`）**：
   - 将选中目标按 `(group_name ASC, target_id ASC)` 排序；同一业务分组内按 `batch_size` 顺序切块（优先保持同组目标在同一批，便于视觉模型语义聚焦与操作员按组排查）；
   - 建任务页实时估算：
     - 若视频已探测时长则按真实时长计算 `total_raw_frames`，否则按目录扫描阶段异步探测或基于文件估算，展示：
       `预计抽帧数 × 视图数(1/4/9) × 批次数(ceil(N/batch_size))`（并提示过滤去重后实际帧数通常更低），超过预警阈值（如 `50,000` 请求）显示醒目橙色提示。
   - **追加目标**：向已有任务追加新 `target_id` 集合时，以 `max(batch_index) + 1` 为起点追加新批次，写入更新后的 `snapshot_json`，为所有已保留帧补建新 `frame_batches`，不改动任何历史 `batch_index`。
   - **重跑语义**：
     - 失败批次重跑 / 指定节点产出重跑：单事务内将目标活跃批次标为 `is_active = 0, status = 'SUPERSEDED'`，递增对应 `frames.result_revision`，并按新 `result_revision` 插入 `is_active = 1, status = 'PENDING', lease_version = 0` 新批次。
2. **按帧/视图亲和真并发调度器（`dispatcher.py`）**：
   - **同构保护**：任务创建时校验勾选的所有启用节点是否具有相同的 `mode` 与 `parser_profile`；不一致时默认阻止，仅在操作员显式勾选“允许混用不同规格节点（知悉口径可能不一致）”后放行，且 `frame_batches` 始终记录实际执行的 `endpoint_id`、`actual_model` 与 `actual_parser_profile`。
   - **载荷前缀缓存友好**：每个 OpenAI `chat/completions` 请求的 `messages` 固定为：
     - `system`：固定简短系统指令；
     - `user` content 数组：**索引 0 固定为图像 `image_url`（同一视图字节完全一致），索引 1 为当前批次的目标清单提示词**，最大化配合 vLLM Automatic Prefix Caching。
   - **视图亲和与真并发槽位分配**：
     - 每个健康节点 `E` 维护 `in_flight_count < E.max_concurrency` 与亲和视图集 `owned_views[E]`（元素为 `(frame_id, tile_index)`）；
     - 派发优先级：
       1. 先从 `owned_views[E]` 中挑选尚未派发完毕的 `PENDING` 批次（保证同一视图的所有对象批次集中在同一节点，且可并发占满 `E.max_concurrency` 槽位）；
       2. 若 `owned_views[E]` 已无更多 `PENDING` 批次但 `E` 仍有空闲槽位，则优先认领**已有部分批次完成（优先补齐断点续跑中未完成批次的帧，使帧尽快进入复核）**、其次按 `frame_id ASC` 顺序认领一个新的未被其他节点占用的 `(frame_id, tile_index)` 加入 `owned_views[E]`；
       3. 仅当全部未完成视图均已被其他节点认领且某慢节点积压明显时，才允许健康空闲节点窃取（work-stealing）剩余 `PENDING` 批次，避免尾部拖尾。
   - **租约代次幂等状态流转**：
     - **获取租约**（单写事务）：
       ```sql
       UPDATE frame_batches
       SET status = 'RUNNING',
           lease_version = lease_version + 1,
           attempt_id = :attempt_id,
           endpoint_id = :endpoint_id,
           leased_at = :now,
           updated_at = :now
       WHERE batch_id = :batch_id
         AND is_active = 1
         AND status = 'PENDING';
       ```
     - **提交成功**（单写事务）：
       ```sql
       UPDATE frame_batches
       SET status = 'SUCCEEDED',
           actual_model = :model,
           actual_parser_profile = :parser_profile,
           latency_ms = :latency_ms,
           prompt_tokens = :prompt_tokens,
           completion_tokens = :completion_tokens,
           raw_response_excerpt = :excerpt,
           error_code = NULL,
           error_message = NULL,
           finished_at = :now,
           updated_at = :now
       WHERE batch_id = :batch_id
         AND lease_version = :lease_version
         AND status = 'RUNNING'
         AND is_active = 1;
       ```
       仅当 `rowcount == 1` 时才写入 `detections`、`target_view_judgments` 并重算该帧跨块 NMS 与帧汇总状态；若 `rowcount == 0`，立即回滚并静默丢弃迟到响应。
     - **租约回收（冷却/超时/暂停/启动对账）**（单写事务）：
       ```sql
       UPDATE frame_batches
       SET status = 'PENDING',
           lease_version = lease_version + 1,
           attempt_id = NULL,
           endpoint_id = NULL,
           leased_at = NULL,
           updated_at = :now
       WHERE batch_id = :batch_id
         AND status = 'RUNNING'
         AND is_active = 1;
       ```
       回收时同步递增 `lease_version`，彻底封堵在途旧请求在回收后、重派前窗口内误写。
3. **容错、冷却、磁盘保护与重启对账（`recovery.py`）**：
   - **单节点冷却**：节点出现连接拒绝、连续 3 次超时/5xx 或收到 `HTTP 429` 时，置入 `COOLDOWN`（默认 60 秒，实时在监控面板标红展示原因与倒计时），立即将其名下所有 `RUNNING` 批次回收回池由其他健康节点接管；冷却到期后自动放行 1 个探测批次（半开状态），成功即恢复全并发。
   - **单批次重试**：网络/超时/5xx/截断/格式校验失败，若 `retry_count < max_retries`（默认 2），递增 `retry_count` 并回池重试；达到上限标记 `FAILED` 并写入 `UNJUDGED` 判定。
   - **自动暂停条件**：全部选中节点均处于冷却/禁用状态，或 `<data_dir>` 所在分区可用空间 `< min_free_disk_gb`（默认 10 GB）时，自动将任务置为 `PAUSED` 并记录 `pause_reason`。
   - **服务启动对账**：
     1. 清空 `<data_dir>/tmp/`、`<data_dir>/playground_tmp/` 及残留的 `<data_dir>/exports/.staging-*`；
     2. 清理 `frames/<task_id>/` 中未对应到 `preprocess_status = 'RETAINED'` 的孤立文件；
     3. 将所有 `frame_batches` 中滞留的 `RUNNING` 租约原子回收为 `PENDING`（递增 `lease_version`）；
     4. 将重启前处于 `PREPROCESSING` / `RUNNING` 的任务统一置为 `PAUSED`（`pause_reason = 'SERVER_RESTARTED'`），在界面顶部提供醒目提示与“一键继续”入口，避免未确认远端推理服务状态或故障重启后静默打满 GPU 或引发重启循环。

### 4.6 独立模型测试台（`playground/`）与任务内小样试测

1. **模型测试台（完全隔离）**：
   - 严禁读写 `tasks`、`videos`、`frames`、`frame_batches`、`target_view_judgments`、`detections` 表；仅只读引用 `endpoints`（含 `secrets.json`）及可选快捷读取 `targets` 列表作为输入草稿；
   - 文件上传流式落盘至 `<data_dir>/playground_tmp/<session_id>/`（限制默认单图 ≤ 30 MB、单视频 ≤ 500 MB）；
   - 视频按用户设定 `interval_sec`（默认 `2.0`）与 `max_frames`（默认 `8`，上限 `30`）调用同一 `ffmpeg` 旋转烘焙提取器生成帧图并记录实测宽高；
   - 支持两种运行模式：
     - `FREE_PROMPT`：直接发送用户自定义提示词，展示每个节点的纯文本原始响应、耗时与 Token；
     - `TARGET_SIMULATION`：输入测试目标词列表与切块模式（`FULL`/`GRID_2X2`/`GRID_3X3`），复用正式管线的 `prompts.py` + `tiling.py` + `parsers/` + `guardrails.py`，输出每个节点的有效框、被护栏过滤的框及原因、跨块 NMS 结果、耗时与原始文本，支持多节点并发并排对比；
   - 后台定时任务每 15 分钟清理超过 2 小时的会话目录，服务启动时全量清空 `playground_tmp/`。
2. **任务内小样试测**：
   - 从新建任务页已勾选的服务器视频中均匀抽取 5–10 帧到 `playground_tmp/sample-<id>/`（复用隔离目录，不污染正式任务表与去重库），按当前任务配置（选中目标、分批大小、切片模式、节点池）立即跑完并可视化展示带框图与原始响应；确认后再创建并启动正式全量任务。

### 4.7 双模式快照导出与 CVAT 对接（`export/`）

1. **单事务快照与原子发布流程**：
   1. 检查磁盘剩余空间 ≥ `min_free_disk_gb`；
   2. 开启 SQLite 单一读事务（`BEGIN DEFERRED` + 首查锁定 WAL 快照），一次性读取任务快照、目标、保留且未人工删除帧、活跃批次、全部 `target_view_judgments` 与有效 `detections`（`filtered_reason IS NULL AND suppressed_by IS NULL`），随后关闭读事务；
   3. 在内存中计算每帧每目标的三态聚合值（`1`/`0`/空）与 `partial_coverage`；
   4. 按导出模式过滤帧集合：
      - **`CVAT_PREANNOTATION`（默认）**：纳入 `deleted_by_user == 0` 且在所选目标中至少有 1 个目标帧级结论为 `PRESENT (1)` 的帧；同时将其中任一所选目标为 `UNJUDGED` 或存在 `partial_coverage == 1` 的帧写入 `incomplete_review.csv`；
      - **`STRICT_COMPLETE`（直训用）**：仅纳入 `deleted_by_user == 0`、**全部所选目标在所有计划视图均已完成判定（无任何 `UNJUDGED` 且无 `partial_coverage`）**、且至少命中 1 个所选目标的帧；
   5. 处理「忽略 0 命中目标」（默认开）：若开启，仅保留在最终导出帧集合中命中数 ≥ 1 的类别，按 `target_id` 稳定排序分配 `yolo_class_id`（0-based）与 `coco_category_id`（1-based），并写入 `class_map.json`；
   6. 处理数据集划分：
      - `NONE`（默认，整包导入 CVAT）：`split = "all"`；
      - `VIDEO_HASH_80_20`：按 `int(video_sha256[:8], 16) % 10 < 8` 归入 `train`，否则归入 `val`（单视频时全部归入 `train` 并在 `README.txt` 说明，严禁同视频帧跨切分泄漏）；
   7. 先在 `<data_dir>/exports/.staging-<export_id>/` 构建全部文件：
      - `images/<file_name>`：优先 `os.link` 同盘硬链接不可变原图，跨文件系统（`EXDEV`）自动回退 `shutil.copy2`；
      - `labels.csv`、`sources.csv`、`class_map.json`、`README.txt`；
      - `incomplete_review.csv`（CVAT 预标注模式下生成）；
      - 框检测任务额外生成 `annotations_coco.json`（若分片则同时生成 `annotations_coco_train.json` / `annotations_coco_val.json`）与 `yolo/`（含 `data.yaml`、`images/` 硬链接与 `labels/*.txt`）；
   8. 对暂存目录执行导出自检（图像文件数与 CSV/COCO/YOLO 严格一致、所有框在 `[0, W] × [0, H]` 内、无空标签映射），校验通过后执行 `os.replace` 原子发布为 `exports/export-<YYYYMMDD-HHMMSS>-<short_id>/`。

---

## 5. HTTP API 契约总览

所有接口挂在 `/api` 前缀下，JSON 统一返回明确错误结构 `{"error_code": "...", "message": "...", "detail": ...}`；无登录鉴权。

| 分组 | 方法与路径 | 核心职责 |
|---|---|---|
| **系统与生命周期** | `GET /api/health` | 专属健康检查，返回 `{"service": "frame-labeler", "version": "...", "pid": 1234}` |
| | `GET /api/system/status` | 服务运行状态、数据目录路径、磁盘剩余空间/阈值、当前活跃任务摘要 |
| | `POST /api/system/shutdown` | 优雅暂停任务、WAL checkpoint 并退出服务 |
| **设置与目录** | `GET /api/settings` / `PUT /api/settings` | 读写白名单目录、磁盘阈值、抽帧/坏帧/去重/分批/护栏默认配置 |
| | `GET /api/fs/browse?path=...` | 白名单内服务器目录树浏览与视频数量统计 |
| **模型节点池** | `GET /api/endpoints` / `POST /api/endpoints` | 列出/新增节点（返回 `has_api_key`，不回传明文） |
| | `PUT /api/endpoints/{id}` / `DELETE /api/endpoints/{id}` | 修改（改 `base_url` 自动清旧 key）/删除节点 |
| | `POST /api/endpoints/{id}/test` | 连通性测试（细化连接拒绝/鉴权失败/模型不存在/超时等原因） |
| **对象库** | `GET /api/targets` / `POST /api/targets` | 按分组/归档筛选查询、单条新增 |
| | `PUT /api/targets/{id}` | 编辑名称/分组/描述/归档状态（`target_id` 不可变） |
| | `POST /api/targets/import` / `GET /api/targets/export` | UTF-8 CSV/TXT 批量导入（含冲突预检报告）与导出 |
| **模型测试台** | `POST /api/playground/upload` | 流式上传单图或短视频并按参数抽帧，返回 `session_id` 与帧列表 |
| | `POST /api/playground/run` | 并发调用 1..N 个节点（自由提示词或目标识别模拟），返回结构化框、过滤原因、耗时与原始文本 |
| | `GET /api/playground/sessions/{sid}/frames/{fname}` | 获取测试台帧原图 |
| | `DELETE /api/playground/sessions/{sid}` | 手动清理测试会话 |
| **任务与试测** | `POST /api/tasks/estimate` | 扫描勾选目录/视频并估算帧数与总请求量 |
| | `POST /api/tasks/sample-test` | 从选中服务器视频抽 5–10 帧即时试测 |
| | `GET /api/tasks` / `POST /api/tasks` | 历史任务列表 / 创建并冻结快照 |
| | `GET /api/tasks/{id}` / `DELETE /api/tasks/{id}` | 任务详情 / 删除未运行或已结束任务（可选清帧） |
| | `POST /api/tasks/{id}/start` \| `pause` \| `resume` \| `cancel` | 任务状态机控制（单全量任务互斥校验） |
| | `POST /api/tasks/{id}/retry-failed` | 一键仅重试所有活跃失败批次（推进 `result_revision`） |
| | `POST /api/tasks/{id}/rerun-endpoint` | 定向重跑某节点产出批次 |
| | `POST /api/tasks/{id}/append-targets` | 向已有任务追加新对象并生成追加批次 |
| | `GET /api/tasks/{id}/monitor` & `GET /api/tasks/{id}/events` | 处理漏斗、视频清单、节点并发/冷却/速率状态（轮询 + SSE 实时流） |
| **复核与删错** | `GET /api/tasks/{id}/frames` | 组合筛选（目标/视频/节点/覆盖度/命中/已删除/需重看）分页列表 |
| | `GET /api/tasks/{id}/frames/{fid}` | 帧详情（坐标、判定状态、有效框、过滤框、批次来源、修订版本） |
| | `GET /api/tasks/{id}/frames/{fid}/image` | 读取不可变原图（支持缩略图参数 `?thumb=320` 加速网格页） |
| | `POST /api/tasks/{id}/frames/delete` / `restore` | 单帧或批量标记 `DELETED_BY_USER` 及撤销恢复 |
| | `POST /api/tasks/{id}/frames/{fid}/mark-reviewed` | 绑定当前 `result_revision` 消除“结果已更新需重看”标记 |
| **联合导出** | `POST /api/tasks/{id}/exports` | 触发只读快照原子导出（切换 CVAT 预标注 / 严格完整、忽略 0 命中、划分模式） |
| | `GET /api/tasks/{id}/exports` | 列出历史导出包及 `README.txt` 摘要与磁盘路径 |

---

## 6. 轻量 Web 前端设计（5 个页面）

1. **视觉与交互原则**：零框架构建、高信息密度工具型界面，纯文本转义渲染一切外部/模型输出（禁用 `innerHTML` 拼接不可信字段）。
2. **坐标一致的画框组件（`bbox_viewer.js`）**：
   - 使用与原图等比的 `<svg viewBox="0 0 W H">` 叠层直接绘制落盘像素坐标框与类别标签，任意缩放或高 DPI 屏下严格像素对齐；
   - 支持开关显示被护栏过滤的灰框（排查误滤，默认关闭，测试台和详情页可切换）及按类别高亮。
3. **五页面职责映射**：
   - **设置页**：节点池卡片（在线测试连通与错误分类展示）、目录白名单增删、全局默认参数、磁盘告警与“停止服务”安全确认按钮；
   - **对象库页**：左侧分组导航 + 右侧表格搜索/行内编辑/归档 + CSV/TXT 批量导入预览弹窗；
   - **模型测试台**：左侧上传区（图/视频参数）与模式切换（自由提示词 / 目标识别模拟 + 切块选项）+ 多节点勾选；右侧多节点并排对比面板（带框图、有效框/过滤框表、耗时/Token、可折叠纯文本原始响应）；
   - **任务与试测页**：服务器白名单目录树多选、对象分组全选/多选、同构节点校验与混跑警示、实时总请求量计算器、5–10 帧小样试测抽屉、创建并启动按钮与历史任务切换；
   - **进度、复核与导出页**：顶部漏斗统计 + 节点实时状态条（速率/并发/冷却倒计时/报错）+ 暂停/继续/重试失败批次；中部网格与大图复核区（键盘 `←/→` 切图、`Delete/X` 删帧、`Z` 撤销、批量勾选、“结果已更新需重看”标识）；底部或抽屉式导出面板（模式切换、参数勾选、导出结果路径与统计展示）。

---

## 7. Ubuntu 22.04 / 24.04 双击启动器设计

1. **安装脚本（`scripts/install_ubuntu.sh`）**：
   - 检查 `/etc/os-release`、`python3 >= 3.10`、`python3-venv`、`ffmpeg`、`ffprobe`；缺失时给出明确 `sudo apt install` 指令退出；
   - 创建项目 `.venv` 并安装依赖；
   - 生成 `~/.config/frame-labeler/launcher.env`（默认 `HOST=0.0.0.0`、`PORT=8765`、`DATA_DIR=$HOME/frame-labeler-data`）；
   - 写入 `~/.local/share/applications/frame-labeler.desktop` 与 `~/Desktop/frame-labeler.desktop`，尝试设置 GNOME 桌面可执行信任属性。
2. **启动脚本（`scripts/launch_frame_labeler.sh`）**：
   - 探测 `http://127.0.0.1:$PORT/api/health`：
     - 返回 `service == "frame-labeler"` → 直接 `xdg-open http://127.0.0.1:$PORT`；
     - 端口被其他进程占用 → 弹窗（`zenity --error` / `notify-send` 兜底）提示端口冲突与配置文件路径；
   - 使用 `flock -n 9` 持有 `<data_dir>/frame-labeler.lock` 后在后台拉起 `uvicorn`，保证进程存活期间锁不释放、异常崩溃内核自动释放锁；
   - 轮询 `/api/health` 最长 20 秒，就绪后自动拉起默认浏览器；超时或进程早退则读取 `<data_dir>/logs/server.log` 尾部弹窗报错。

---

## 8. 阶段 0 前置验证方案与自动化测试矩阵

### 8.1 阶段 0 编码前摸底（锁定两大外部契约）

1. **5090D2 `WeVisOne-VL-4B` 真实实测（`scripts/phase0_probe_model.py`）**：
   - 准备 6–10 张真实无人机抽帧（含单小目标、多目标、清晰阴性、暗光、相似连帧）；
   - 实测并记录：原始输出 token/JSON 语法、空目标表达、`finish_reason` 截断行为、`batch_size`（5/8/10/15）召回与幻觉对比、整图 vs `2×2` vs `3×3` 小目标召回、vLLM Prefix Caching 冷/热延迟与吞吐；
   - 产出：锁定的 `wevisone_token` 解析器正则/状态机规则与测试夹具（fixture）。
2. **CVAT 最小往返样包实测（`scripts/phase0_verify_cvat_pack.py`）**：
   - 构造含 3 张图片（含不同子目录同名视频去重后的唯一文件名）、中文类别名、单图多类别多框的最小样包；
   - 实测导入目标 CVAT 版本的 `COCO 1.0` 单 JSON 与 `Ultralytics YOLO Detection 1.0` ZIP，核对中文编码、坐标像素对齐与类别映射无错位，锁定导出字段后再固化阶段 2 代码。

### 8.2 自动化单元测试与集成测试矩阵

| 测试域 | 核心覆盖场景 |
|---|---|
| 路径与密钥安全 | 白名单为空拒绝、`..` 穿越、symlink 逃逸、`secrets.json` 权限 `0600`、改 `base_url` 自动清旧 key、日志不泄密 |
| 视频与抽帧基准 | `attached_pic` 排除、SHA-256 去重、换源检测 `SOURCE_CHANGED`、旋转视频烘焙为正立 JPEG、`actual_pts_ms` 记录、单视频累计 3 帧失败标 `ERROR` |
| 坏帧与 dHash 去重 | 纯黑/纯白/纯色拦截、暗光有内容帧不误杀、dHash 确定性顺序、任务内 vs 全局去重范围隔离、汉明距离边界 |
| 切片、解析与护栏 | `2×2`/`3×3` 精确重叠与边界覆盖、缩放逆变换、满图/过小/反向/未知类过滤、`finish_reason=length` 拦截、跨块 NMS 优先级（置信度 > 非触边 > 大面积） |
| 分批与租约幂等 | 200+ 对象确定性分批、追加对象不重切旧批、过期 `lease_version` 迟到响应丢弃、节点冷却回池接管、修订重跑隔离旧版、重启启动对账 |
| 严格三态聚合 | 单视图阳性+他视图未判完=`PRESENT(partial)`、全视图阴性=`ABSENT(0)`、任一视图失败无阳性=`UNJUDGED(空)`、仅检出过滤框=`NEGATIVE(FILTERED_ONLY)` |
| 隔离与双模式导出 | Playground 不写正式表、单读事务并发删帧下快照一致、CVAT 预标注 + `incomplete_review.csv` vs 严格完整包过滤、忽略 0 命中 + `class_map.json`、按视频哈希 8:2 不跨视频泄漏、COCO/YOLO 坐标逆验 |
