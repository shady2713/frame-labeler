# frame-labeler 详细技术方案（v1.2 对应设计）

> 本文档基于权威需求规格 [REQUIREMENTS.md](./REQUIREMENTS.md)（v1.2）编制，定义工程目录、系统架构、SQLite 9 表 DDL 与事务/迁移模型、安全边界、预处理流水线、单活任务状态机、多端点按帧亲和全路径 CAS 调度、解析器与护栏、独立模型测试台、双模式快照导出、HTTP API 契约、轻量前端结构及 Ubuntu 桌面启动器实现细节。

---

## 1. 技术栈与运行约束

### 1.1 技术选型（单进程零重型依赖）

| 层次 | 选型 | 版本约束与理由 |
|---|---|---|
| 运行环境 | Ubuntu 22.04 / 24.04 LTS | 仅支持 Linux，利用原生 `flock`、同盘硬链接、`.desktop` 桌面入口 |
| Python | Python 3.10 – 3.12 | 兼容 Ubuntu 22.04 默认 3.10 与 24.04 默认 3.12（禁用 3.11+ 独占语法如 `datetime.UTC` / `TaskGroup`） |
| Web 框架 | FastAPI + Uvicorn | 异步 HTTP 服务、OpenAPI Schema 自动生成、SSE 进度推送、静态资源托管 |
| 数据存储 | 内置 `sqlite3`（WAL 模式） | 零外部数据库进程，通过 `isolation_level=None` + 显式 `BEGIN IMMEDIATE` 序列化写入保障并发幂等 |
| 视频处理 | 系统 `ffmpeg` / `ffprobe` | 子进程异步调用，支持旋转烘焙、主视频流筛选与 PTS 读取 |
| 图像处理 | Pillow | EXIF 方向烘焙、落盘 JPEG 实测尺寸、坏帧统计、64 位 dHash、切块裁剪与等比缩放 |
| HTTP 客户端 | `httpx.AsyncClient` | 连接池复用、独立超时控制、多端点并发调用 |
| Web 前端 | 原生 HTML5 + CSS3 + ES Modules | 零 Node/Webpack/Vite 构建链路，SVG 矢量叠加画框，纯文本转义防 XSS |
| 测试框架 | `pytest` + `pytest-asyncio` + `httpx` | 覆盖核心算法、全路径租约 CAS、状态机互斥、故障转移、导出与 CVAT 契约校验 |

### 1.2 进程与并发模型

- **单进程单事件循环**：Uvicorn 单 worker（`--workers 1`）运行，进程内状态机、共享并发信号量与 SQLite 单写者锁天然一致。
- **异步 I/O 与阻塞卸载分层**：
  - OpenAI 推理请求：`httpx.AsyncClient` 在事件循环内并发执行，受每节点共享 `asyncio.Semaphore` 统一预算约束；
  - `ffmpeg` / `ffprobe`：`asyncio.create_subprocess_exec` 异步执行，受全局子进程信号量约束，按单帧超时杀死子进程；
  - Pillow 图像计算（坏帧检测、dHash、切片 JPEG 编码）与文件哈希：通过有限线程池（`ThreadPoolExecutor`，默认 `min(8, os.cpu_count())`）执行，避免阻塞事件循环；
  - SQLite 写入：通过单写者串行化执行器（`threading.RLock` + `isolation_level=None` + 显式 `BEGIN IMMEDIATE`）执行，读操作使用 WAL 独立只读连接，消除读写互锁与 `SQLITE_BUSY` 升级死锁。

---

## 2. 工程目录结构

```text
frame-labeler/
├── pyproject.toml                  # 依赖声明、pytest/ruff 配置
├── README.md
├── docs/
│   ├── REQUIREMENTS.md             # 需求规格（v1.2，唯一权威）
│   ├── TECHNICAL_DESIGN.md         # 详细技术方案（本文档）
│   └── FEATURE_LIST.md             # 详细功能单与验收清单
├── scripts/
│   ├── install_ubuntu.sh           # 一次性安装脚本（环境检查、venv、桌面图标）
│   ├── launch_frame_labeler.sh     # .desktop 入口脚本（按绑定地址探测、flock 锁、弹窗）
│   ├── phase0_probe_model.py       # 阶段 0：WeVisOne-VL-4B 接口/语法/吞吐/过滤摸底脚本
│   └── phase0_verify_cvat_pack.py  # 阶段 0：最小 COCO 1.0 / YOLO ZIP 样包生成与结构自检
├── src/
│   └── frame_labeler/
│       ├── __init__.py
│       ├── __main__.py             # CLI/服务入口（python -m frame_labeler）
│       ├── config.py               # 运行时路径、端口、环境变量、默认阈值与配额常量
│       ├── db/
│       │   ├── connection.py       # SQLite WAL 连接管理、单写者 BEGIN IMMEDIATE 事务、只读快照
│       │   ├── migrations.py       # 原子迁移（禁 executescript，同事务推进 PRAGMA user_version）
│       │   └── repositories.py     # 分域数据访问（严格经活跃批次 JOIN 读取判定与检测框）
│       ├── security/
│       │   ├── paths.py            # 目录白名单、realpath 解析、符号链接与穿越拦截
│       │   ├── secrets.py          # secrets.json 0600 原子读写、绑定 base_url/version、fail-closed、日志脱敏
│       │   └── csrf.py             # 同源 Origin/Referer 与 X-Requested-With 防跨站中间件
│       ├── media/
│       │   ├── video_probe.py      # ffprobe 选流、SHA-256、stat(dev/ino/size/mtime) + 抽样换源校验
│       │   ├── extractor.py        # 均匀抽帧、旋转烘焙、PTS 归一化、tmp 校验 + fsync + 原子落盘
│       │   ├── filters.py          # 黑帧/纯色坏帧（全局+局部对比度）、64 位 dHash 与任务/全局去重
│       │   └── tiling.py           # FULL/2x2/3x3 切片、局部边界裁剪逆映射、跨块 NMS
│       ├── inference/
│       │   ├── limiter.py          # 每节点共享并发信号量（主任务保底 + 测试台/小样/探活共池）
│       │   ├── openai_client.py    # 标准 OpenAI Vision 客户端、图在前载荷、finish_reason 严格校验
│       │   ├── prompts.py          # 框检测/纯分类系统提示词与对象批次提示词构造
│       │   ├── parsers/
│       │   │   ├── base.py         # 解析器协议与严格结构化解析结果定义
│       │   │   ├── wevisone.py     # wevisone_token 解析器（阶段 0 实测锁定语法）
│       │   │   ├── json_bbox.py    # 标准 JSON 框坐标解析器
│       │   │   └── json_cls.py     # 纯分类严格布尔 JSON 解析器
│       │   └── guardrails.py       # 切片局部校验、整图/满块/过小/非法/未知类过滤护栏
│       ├── scheduler/
│       │   ├── batching.py         # 按组确定性分批、基于实际 batch_plan 估算、停稳态追加与重跑
│       │   ├── state_machine.py    # 单活任务状态机（DB 唯一约束 + run_epoch 转换表）
│       │   ├── engine.py           # 主任务协调器（预处理 -> 推理调度 -> 暂停/恢复/取消）
│       │   ├── dispatcher.py       # 视图亲和调度、全路径 CAS 回调、按代次冷却与半开探测
│       │   └── recovery.py         # 启动双向对账（清孤儿 + 查缺失文件 + 回收租约 + 统一置 PAUSED）
│       ├── playground/
│       │   └── service.py          # 隔离测试台、上传图 EXIF 烘焙、容量与会话保护、多节点并发对比
│       ├── export/
│       │   ├── planner.py          # 导出任务保护锁、流式单读快照、双模式筛选、按视频哈希分片
│       │   ├── writers.py          # 硬链接/复制、labels/sources/incomplete CSV、class_map、README
│       │   ├── coco.py             # COCO 1.0 JSON 生成与自检
│       │   └── yolo.py             # Ultralytics YOLO 1.0 目录与 CVAT ZIP（复用阶段 0 契约）
│       ├── api/
│       │   ├── app.py              # FastAPI 装配、先迁移后挂载、CSRF 中间件、错误处理、静态托管
│       │   ├── schemas.py          # Pydantic 请求/响应模型
│       │   └── routes/
│       │       ├── system.py       # 健康检查、服务状态、磁盘监控、优雅停止
│       │       ├── settings.py     # 全局设置、目录白名单、目录树浏览
│       │       ├── endpoints.py    # 模型节点 CRUD（软退役、版本递增）、连通测试
│       │       ├── targets.py      # 对象库 CRUD、CSV/TXT 批量导入导出
│       │       ├── playground.py   # 模型测试台上传、运行、安全取帧与会话清理
│       │       ├── tasks.py        # 请求量预估、小样试测、任务控制、追加/重跑与 SSE 监控
│       │       ├── review.py       # 多维筛选、帧详情/原图、删帧撤销、带 expected_revision 标记已审
│       │       └── exports.py      # 导出触发、导出历史与摘要查看
│       └── web/                    # 轻量原生前端（零构建）
│           ├── index.html
│           ├── styles/app.css
│           └── js/
│               ├── main.js         # Hash 路由、全局状态与错误提示
│               ├── api.js          # Fetch 封装（自动附带 X-Requested-With）与 SSE 订阅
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
    ├── unit/                       # 算法、安全、解析、护栏、全路径 CAS、状态机、导出契约单测
    └── integration/                # Mock OpenAI 服务与真实 ffmpeg 合成视频闭环测试
```

---

## 3. 数据存储与 SQLite 9 表架构

### 3.1 数据目录布局、权限与持久性边界

```text
<data_dir>/
├── db.sqlite               # 主数据库（WAL 模式）
├── db.sqlite-wal / -shm    # WAL 运行期文件
├── secrets.json            # 权限 0600，存端点绑定密钥（含 bound_base_url 与 config_version）
├── frame-labeler.lock      # flock 单实例锁文件
├── logs/
│   └── server.log          # 按大小轮转服务日志（经密钥脱敏过滤器过滤）
├── frames/<task_id>/       # 不可变保留帧（权限 0444，文件名 <sha8>_<frame_id>_t<ms>.jpg）
├── tmp/                    # 抽帧暂存目录（启动对账清空）
├── playground_tmp/         # 测试台上传与抽帧临时目录（受总容量限制，启动清空 + 定时清理）
└── exports/
    ├── .staging-<id>/      # 导出构建暂存目录（异常 finally 清理 + 启动对账清理）
    └── export-<ts>-<id>/   # 原子发布后的正式导出目录
```

- **硬链接权限约束**：导出 `images/` 与 `yolo/images/` 同盘通过 `os.link` 硬链接到 `frames/<task_id>/*.jpg`（共享 inode）。保留帧在落盘前即 `fsync` 并设为 `0o444`，导出阶段不再改动图片权限，仅将导出元数据文件设为 `0o444`，导出目录保持 `0o755` 便于用户归档或删除旧导出包。
- **持久性承诺边界**：本工具承诺**应用进程崩溃安全**（`SIGKILL`/OOM/异常退出不损坏库结构与已提交一致性）：使用 SQLite `WAL + NORMAL`、关键帧/密钥/导出暂存写前 `fsync`、启动双向对账（清孤儿文件并隔离磁盘缺失的 `RETAINED` 帧）及显式 `ENOSPC` 容错；不承诺物理主机突然断电后未落盘最近提交的零丢失（若遭遇断电导致文件与库不齐，启动双向对账保证缺失帧绝不派发与导出）。

### 3.2 SQLite 运行参数、事务与原子迁移规范

- **连接初始化**：
  - Python 3.10 与 3.12 统一使用 `sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)` 显式管理事务，彻底避开两个版本在默认隐式事务上的差异；
  - 建连即执行：`PRAGMA journal_mode = WAL;`、`PRAGMA synchronous = NORMAL;`、`PRAGMA foreign_keys = ON;`、`PRAGMA busy_timeout = 10000;`、`PRAGMA temp_store = MEMORY;`。
- **原子版本迁移（`db/migrations.py`）**：
  - **严禁调用 `cursor.executescript()`**（其隐式 `COMMIT` 会破坏外层事务原子性）；
  - 启动阶段在挂载 API 路由和调度器之前，先读取 `PRAGMA user_version`：
    - 若 `db_version > APP_SCHEMA_VERSION`：立即拒绝启动并弹窗/记录明确版本过高错误；
    - 若 `db_version < APP_SCHEMA_VERSION`：按版本号顺序逐级迁移，每一级在单次 `BEGIN IMMEDIATE` 内逐条 `conn.execute(...)` 执行 DDL/数据变更与完整性校验，最后同事务执行 `PRAGMA user_version = <next>` 与 `COMMIT`；任一语句失败立即 `ROLLBACK` 并中止启动，绝不留下半成品表结构。
- **单写者与快照读**：
  - 所有写操作经 `Database.write_tx()` 获取进程内 `RLock` 并显式执行 `BEGIN IMMEDIATE` → 操作 → `COMMIT`/`ROLLBACK`；
  - 导出和复杂报表经 `Database.read_snapshot()` 使用独立只读连接执行 `BEGIN DEFERRED` + 首条 `SELECT` 建立 WAL 一致时间点快照。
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
- `blank_filter`: `{"enabled": true, "preset": "standard", "solid_std_max": 6.0, "solid_range_max": 18.0, "solid_block_std_max": 8.0, "black_mean_max": 15.0, "black_std_max": 12.0, "white_mean_min": 245.0, "white_std_max": 12.0, "version": "blank-v1"}`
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
    config_version  INTEGER NOT NULL DEFAULT 1,
    enabled         INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    archived        INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX idx_endpoints_active ON endpoints (archived, enabled, mode);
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

#### 4. `tasks`（任务主表、冻结快照与单活唯一约束）

```sql
CREATE TABLE tasks (
    task_id               TEXT PRIMARY KEY,
    name                  TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN (
                              'QUEUED', 'PREPROCESSING', 'RUNNING', 'PAUSED',
                              'COMPLETED', 'COMPLETED_WITH_FAILURES', 'CANCELLED', 'FAILED'
                          )),
    run_epoch             INTEGER NOT NULL DEFAULT 0,
    snapshot_json         TEXT NOT NULL,  -- 冻结目标、批次计划(含 plan_version)、节点版本快照与运行参数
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

-- 数据库层强制保证全系统同一时刻最多只有 1 个处于 PREPROCESSING 或 RUNNING 的全量任务
CREATE UNIQUE INDEX uq_tasks_single_active
    ON tasks ((1))
    WHERE status IN ('PREPROCESSING', 'RUNNING');
CREATE INDEX idx_tasks_status_created ON tasks (status, created_at DESC);
```

`snapshot_json` 结构约定：
```json
{
  "schema_version": 2,
  "plan_version": 1,
  "mode": "DETECTION",
  "frame_interval_sec": 2.0,
  "tile_mode": "GRID_2X2",
  "tile_overlap": 0.15,
  "batch_size": 8,
  "blank_filter": { "...": "..." },
  "dedup": { "enabled": true, "scope": "TASK", "max_hamming": 6, "version": "dhash64-v1" },
  "guardrails": { "min_box_px": 8, "max_box_coverage": 0.95, "full_tile_coverage": 0.95, "nms_iou": 0.50 },
  "endpoints": [
    {
      "endpoint_id": "ep_01",
      "name": "5090D2-WeVisOne-01",
      "base_url": "http://192.168.1.50:8000/v1",
      "model": "tencent/WeVisOne-VL-4B",
      "mode": "DETECTION",
      "parser_profile": "wevisone_token",
      "max_image_edge": 0,
      "config_version": 1
    }
  ],
  "targets": [
    { "target_id": "t_001", "name": "挖掘机", "group_name": "工程机械", "description": "excavator" }
  ],
  "batch_plan": [
    { "batch_index": 0, "group_name": "工程机械", "target_ids": ["t_001", "t_002"], "added_in_plan_version": 1 }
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
    file_dev           INTEGER,
    file_ino           INTEGER,
    file_size_bytes    INTEGER,
    mtime_ns           INTEGER,
    sha256             TEXT,
    sample_sha256      TEXT,  -- 首/中/尾各 64KB 抽样哈希，配合 dev/ino/size/mtime 核验换源
    stream_index       INTEGER,
    stream_start_ms    INTEGER DEFAULT 0,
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

#### 6. `frames`（抽帧、预处理与复核状态表）

```sql
CREATE TABLE frames (
    frame_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id                 TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    video_id                TEXT NOT NULL REFERENCES videos(video_id) ON DELETE CASCADE,
    frame_index_in_video    INTEGER NOT NULL,
    file_name               TEXT NOT NULL UNIQUE,  -- <video_sha256[:8]>_<frame_id>_t<target_t_ms>.jpg
    target_t_ms             INTEGER NOT NULL,
    actual_pts_ms           INTEGER,               -- 相对流起点的实测 PTS（毫秒），不可解析时为 NULL
    width                   INTEGER,               -- 落盘 JPEG 实测宽（唯一坐标基准）
    height                  INTEGER,               -- 落盘 JPEG 实测高（唯一坐标基准）
    luma_mean               REAL,
    luma_std                REAL,
    luma_range              REAL,                  -- p99 - p01 局部对比度指标
    blank_filter_version    TEXT,
    dhash                   TEXT,                  -- 16 位十六进制（64 位感知哈希）
    duplicate_of            INTEGER REFERENCES frames(frame_id) ON DELETE SET NULL,
    duplicate_of_file_name  TEXT,                  -- 不可变来源帧文件名，删旧任务后仍保留可追溯性
    dhash_distance          INTEGER,
    dedup_version           TEXT,
    preprocess_status       TEXT NOT NULL CHECK (preprocess_status IN (
                                'PENDING', 'RETAINED', 'SKIPPED_BLANK', 'DUPLICATE',
                                'EXTRACT_FAILED', 'MISSING_FILE'
                            )),
    inference_status        TEXT NOT NULL DEFAULT 'PENDING' CHECK (inference_status IN (
                                'PENDING', 'RUNNING', 'COMPLETE', 'PARTIAL_FAILED'
                            )),
    result_revision         INTEGER NOT NULL DEFAULT 1,
    has_partial_coverage    INTEGER NOT NULL DEFAULT 0 CHECK (has_partial_coverage IN (0, 1)),
    hit_target_count        INTEGER NOT NULL DEFAULT 0,
    deleted_by_user         INTEGER NOT NULL DEFAULT 0 CHECK (deleted_by_user IN (0, 1)),
    deleted_at              TEXT,
    reviewed_revision       INTEGER,
    reviewed_at             TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    UNIQUE (video_id, frame_index_in_video)
);

CREATE INDEX idx_frames_task_preprocess ON frames (task_id, preprocess_status, frame_id);
CREATE INDEX idx_frames_task_review ON frames (task_id, preprocess_status, inference_status, deleted_by_user, frame_id);
CREATE INDEX idx_frames_dhash_global ON frames (preprocess_status, deleted_by_user, dhash);
```

#### 7. `frame_batches`（最小调度单元、全路径 CAS 租约与活跃版本表）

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
    superseded_at         TEXT,                    -- 被新修订替代时填时间戳，原 status 保持不变供审计
    lease_version         INTEGER NOT NULL DEFAULT 0,
    attempt_id            TEXT,
    endpoint_id           TEXT REFERENCES endpoints(endpoint_id) ON DELETE RESTRICT,
    endpoint_config_ver   INTEGER,
    actual_model          TEXT,
    actual_parser_profile TEXT,
    status                TEXT NOT NULL CHECK (status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED')),
    retry_count           INTEGER NOT NULL DEFAULT 0,  -- 仅累计真实批次失败（超时/5xx/截断/解析错）
    reclaim_count         INTEGER NOT NULL DEFAULT 0,  -- 单独记录冷却/暂停/重启回池次数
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
    UNIQUE (task_id, frame_id, tile_index, batch_index, result_revision),
    UNIQUE (batch_id, task_id, frame_id, tile_index, result_revision)
);

-- 同一 (task_id, frame_id, tile_index, batch_index) 最多仅允许 1 条活跃批次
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
    task_id         TEXT NOT NULL,
    frame_id        INTEGER NOT NULL,
    tile_index      INTEGER NOT NULL,
    target_id       TEXT NOT NULL,
    batch_id        INTEGER NOT NULL,
    result_revision INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('POSITIVE', 'NEGATIVE', 'UNJUDGED')),
    reason          TEXT,   -- 如 FILTERED_ONLY:TOO_SMALL / INVALID_COORDS / PARSE_ERROR / TRUNCATED / TIMEOUT
    created_at      TEXT NOT NULL,
    UNIQUE (batch_id, target_id),
    FOREIGN KEY (batch_id, task_id, frame_id, tile_index, result_revision)
        REFERENCES frame_batches (batch_id, task_id, frame_id, tile_index, result_revision)
        ON DELETE CASCADE
);

CREATE INDEX idx_judgments_frame_target ON target_view_judgments (frame_id, target_id, status);
CREATE INDEX idx_judgments_task_target ON target_view_judgments (task_id, target_id, status, frame_id);
```

#### 9. `detections`（落盘像素坐标检测框表）

```sql
CREATE TABLE detections (
    detection_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id           TEXT NOT NULL,
    frame_id          INTEGER NOT NULL,
    tile_index        INTEGER NOT NULL,
    batch_id          INTEGER NOT NULL,
    result_revision   INTEGER NOT NULL,
    target_id         TEXT NOT NULL,
    x                 REAL NOT NULL,  -- 落盘 JPEG 左上角绝对像素坐标
    y                 REAL NOT NULL,
    w                 REAL NOT NULL,
    h                 REAL NOT NULL,
    confidence        REAL,
    touches_tile_edge INTEGER NOT NULL DEFAULT 0 CHECK (touches_tile_edge IN (0, 1)),
    filtered_reason   TEXT,           -- NULL 为有效框；否则 INVALID_COORDS / FULL_IMAGE_BOX / FULL_TILE_BOX / TOO_SMALL / UNKNOWN_TARGET
    suppressed_by     INTEGER REFERENCES detections(detection_id) ON DELETE SET NULL,
    endpoint_id       TEXT REFERENCES endpoints(endpoint_id) ON DELETE RESTRICT,
    created_at        TEXT NOT NULL,
    FOREIGN KEY (batch_id, task_id, frame_id, tile_index, result_revision)
        REFERENCES frame_batches (batch_id, task_id, frame_id, tile_index, result_revision)
        ON DELETE CASCADE
);

CREATE INDEX idx_detections_frame_active ON detections (frame_id, target_id, filtered_reason, suppressed_by);
CREATE INDEX idx_detections_batch ON detections (batch_id);
```

---

## 4. 核心子系统详细设计

### 4.1 网络边界、路径安全与凭据强绑定（`security/`）

1. **无账号前提下的最小安全护栏**：
   - 默认监听 `127.0.0.1`（本机双击即用）；需局域网多机浏览器访问时，由运维在 `launcher.env` 显式配置指定受控内网网卡 IP 并配合 Ubuntu `ufw` 限制允许网段（明确授权客户端共享本工具管理权限）。
   - **同源防跨站请求中间件（`csrf.py`）**：对所有状态变更请求（`POST`/`PUT`/`DELETE`）：
     - 若请求携带 `Origin` 或 `Referer`，其 `host[:port]` 必须与请求的 `Host` 头严格一致，否则返回 `403 FORBIDDEN`；
     - 要求前端携带固定自定义头 `X-Requested-With: frame-labeler`（由 `web/js/api.js` 自动附带，操作员零感知），阻止其他标签页的跨站表单或简单请求触发停服/删任务/改节点操作。
2. **路径白名单校验（`paths.py`）**：
   - `allowed_video_roots` 为空时直接返回 `403`；
   - 所有路径先经 `os.path.realpath` 解析全部符号链接与 `..`，再校验 `os.path.commonpath([real_path, real_root]) == real_root`；递归扫描对每个发现文件二次校验 `realpath` 与视频扩展名白名单（`.mp4/.mov/.mkv/.avi/.webm/.m4v`，忽略大小写）。
3. **凭据强绑定与抗崩溃更新（`secrets.py`）**：
   - `secrets.json` 结构：
     ```json
     {
       "endpoints": {
         "ep_01": {
           "api_key": "sk-...",
           "bound_base_url": "http://192.168.1.50:8000/v1",
           "config_version": 2
         }
       }
     }
     ```
   - 原子落盘：`os.open(.secrets.tmp, O_WRONLY|O_CREAT|O_TRUNC, 0o600)` → `write` → `fsync` → `os.replace`；
   - **修改 `base_url` 或关键配置时的抗崩溃三步顺序**：
     1. 若 `base_url` 发生变化，**先**从 `secrets.json` 删除该节点旧凭据并落盘 `fsync`；
     2. 在 SQLite 写事务中更新 `endpoints` 并递增 `config_version = config_version + 1`；
     3. 若本次请求显式传入新 `api_key`，写入绑定到「规范化新 `base_url` + 新 `config_version`」的凭据并落盘 `fsync`。
     任意步骤间崩溃均绝不会把旧密钥发往新地址；
   - **发请求前 Fail-Closed 校验**：读取密钥时若存在密钥记录但 `bound_base_url != normalize_url(endpoint.base_url)` 或 `config_version != endpoint.config_version`，拒绝发出请求并返回明确配置异常错误；
   - **端点软退役**：被任何 `tasks`/`frame_batches`/`detections` 引用的节点禁止硬删除（`DELETE` 返回 `409` 或提供“归档退役”接口设 `archived = 1, enabled = 0`），确保历史溯源不断裂；
   - 日志挂载 `SecretScrubFilter`，自动屏蔽 `Authorization` 头与 `secrets.json` 中的明文密钥。

### 4.2 视频探测、换源校验、抽帧、坏帧过滤与 dHash 去重（`media/`）

1. **视频探测与换源保护（`video_probe.py`）**：
   - 选主视频流：`ffprobe -v error -print_format json -show_format -show_streams <path>`，过滤 `codec_type == "video"` 且 `disposition.attached_pic != 1`；读取 `stream_start_ms`（视频流 `start_time` 或容器 `start_time`）、时长、原始宽高、帧率与旋转角。探测失败记 `PROBE_FAILED` 并跳过；
   - 视频级去重：流式分块（1 MB）计算全量 `sha256`、首/中/尾各 64 KB 的 `sample_sha256`，同时记录 `st_dev`、`st_ino`、`st_size`、`st_mtime_ns`；同任务重复 `sha256` 记 `DUPLICATE_VIDEO`；
   - **抽帧前/后双核验防换源**：断点续跑或抽帧打开视频前核验白名单与 `(st_dev, st_ino, st_size, st_mtime_ns)` + `sample_sha256`（任一项变动再补验全量 `sha256`，不一致立即标 `SOURCE_CHANGED`）；每批/单帧抽取结束后复核 `stat` 的 `(st_dev, st_ino, st_size, st_mtime_ns)` 未变，若抽帧期间源文件被原地替换则丢弃当前临时帧并标记 `SOURCE_CHANGED`。
2. **均匀抽帧、PTS 语义与不可变落盘（`extractor.py`）**：
   - 目标帧数：`count = max(1, math.floor(duration_sec / frame_interval_sec))`；采样点：`target_t_sec = duration_sec * (i + 0.5) / count`；
   - 命令：
     ```text
     ffmpeg -nostdin -hide_banner -loglevel info \
       -ss <target_t_sec> -i <video_path> \
       -map 0:<stream_index> -frames:v 1 -q:v 2 \
       -copyts -vf showinfo -map_metadata -1 -y <tmp_jpg_path>
     ```
   - **PTS 基准定义**：解析 `showinfo` 输出的 `pts_time` 后减去 `videos.stream_start_ms` 归一化为相对视频起点的 `actual_pts_ms`（阶段 0/1 使用非零起点 VFR 及 0°/90°/180°/270° 旋转样例实测验证）；若 `showinfo` 无有效 `pts_time`，存 `NULL` 并在界面/CSV 明确展示为 `PTS 未知`（不静默伪造等于 `target_t_ms`）；
   - **复用原 `frame_id` 避免撞唯一键**：对既有 `PENDING`/`EXTRACT_FAILED` 帧重试抽帧时，复用原 `frame_id` 做 `UPDATE`，绝不重复 `INSERT` 撞 `UNIQUE (video_id, frame_index_in_video)`；
   - **唯一坐标基准与原子落盘**：Pillow 解码 `<tmp_jpg_path>` 校验完整性并记录实测 `(width, height)`；保留帧先 `fsync` 文件句柄并设 `0o444`，再同盘 `os.replace` 到 `frames/<task_id>/<sha8>_<frame_id>_t<target_t_ms>.jpg`，单事务提交 `RETAINED` 并创建初始 `frame_batches`；单帧超时（默认 30 秒）记失败，同一视频累计 3 帧失败置 `ERROR`；捕获 `ENOSPC` 时立即清理 `tmp/` 并触发低磁盘暂停。
3. **黑帧/纯色坏帧硬过滤（`filters.py`）**：
   - 将解码图像缩放至最大边长 `640px`（`BILINEAR`，相比 320px 更好保留小目标局部极值）转灰度 `L`，同时计算：
     - 全局亮度均值 `luma_mean` 与全局标准差 `luma_std`；
     - 亮度动态范围 `luma_range = p99 - p01` 与 `8×8` 分块最大局部标准差 `max_block_std`；
   - 仅当**同时缺乏局部目标对比度**时才判定为纯色/黑屏/过曝坏帧 `SKIPPED_BLANK`：
     - 纯色丢帧：`luma_std <= solid_std_max` **且** `luma_range <= solid_range_max` **且** `max_block_std <= solid_block_std_max`；
     - 暗黑坏帧：`luma_mean <= black_mean_max` 且 `luma_std <= black_std_max` 且 `max_block_std <= solid_block_std_max`；
     - 过曝坏帧：`luma_mean >= white_mean_min` 且 `luma_std <= white_std_max` 且 `max_block_std <= solid_block_std_max`；
   - 所有默认阈值在**阶段 0** 用含平场小目标/暗光/黑屏的实拍帧对照校准；命中时记录指标与 `blank_filter_version`，删图不入模型。
4. **64 位 dHash 确定性画面去重**：
   - 按 `(videos.sort_order ASC, frame_index_in_video ASC)` 确定性顺序提交去重判定；
   - `scope == "TASK"`（默认）仅比对当前任务已保留帧；`scope == "GLOBAL"` 比对全库 `preprocess_status = 'RETAINED' AND deleted_by_user = 0` 的帧；
   - `max_hamming <= 7` 时使用 8 字节精确鸽巢桶索引，`>= 8` 精确扫描；命中记 `DUPLICATE`、`duplicate_of`、`duplicate_of_file_name`、`dhash_distance`、`dedup_version` 并立即删除临时图。

### 4.3 切片网格、局部先裁剪逆映射、防幻觉护栏与跨块 NMS（`media/tiling.py` & `inference/`）

1. **切片网格与送图缩放**：
   - `FULL`（1 视图）、`GRID_2X2`（4 视图）、`GRID_3X3`（9 视图），默认重叠 `r = 0.15`（`[0.0, 0.4]`）：
     - `tile_w = min(W, ceil(W / (cols - (cols - 1) * r)))`，`stride_x = (W - tile_w) / (cols - 1)`，第 `c` 列 `[tx0, tx1]`；高方向同理；`tile_index = row * cols + col`。
   - 送图缩放：当端点 `max_image_edge > 0` 且 `max(tw, th) > max_image_edge` 时等比缩放到 `(sent_w, sent_h)` 发送。
2. **先切片局部校验/裁剪，再平移至全图**：
   - 归一化 `0–1000` 坐标先校验有限且未严重越界（`< -50` 或 `> 1050` 直接判 `INVALID_COORDS`），先裁剪到 `[0, 1000]` 再映射到切片局部像素 `[0, tw] × [0, th]`；像素坐标先校验未严重越出 `[0, sent_w] × [0, sent_h]`，逆缩放后先裁剪到切片局部 `[0, tw] × [0, th]`；
   - 确认局部 `x2 > x1` 且 `y2 > y1` 后，再叠加切片原点 `(tx0, ty0)` 并裁剪到落盘 JPEG 边界 `[0, W] × [0, H]`，杜绝模型输出溢入其未看到的邻块区域；
   - 标记 `touches_tile_edge`（`tile_mode != FULL` 且框紧贴当前切片**内部拼接边** ≤ 2px 时为 `1`）。
3. **程序侧防幻觉护栏（顺序执行）**：
   - 类别不在本批次冻结 `target_ids` 内 → `UNKNOWN_TARGET`；
   - 非有限数、严重越界、反向框或面积 `<= 0` → `INVALID_COORDS`；
   - `w / W >= max_box_coverage` 且 `h / H >= max_box_coverage`（默认 `0.95`）→ `FULL_IMAGE_BOX`；
   - 切片模式下 `full_tile_coverage > 0` 且 `w / tw >= full_tile_coverage` 且 `h / th >= full_tile_coverage`（默认 `0.95`，设 `0` 可关闭）→ `FULL_TILE_BOX`；
   - `w < min_box_px` 或 `h < min_box_px`（默认 `8` px）→ `TOO_SMALL`。
   - 被过滤框仍写入 `detections` 并记录 `filtered_reason`，绝不作为有效正框导出。
4. **跨块 NMS 合并与活跃集合同步重算**：
   - **触发范围**：任何修改某帧活跃批次集合的写事务——包括**批次 `SUCCEEDED`、批次终态 `FAILED`、重跑使旧批次 `is_active = 0`、以及 `append-targets`**——都必须在同一写事务内调用 `recompute_frame_aggregates(conn, frame_id, affected_target_ids)`：
     1. 仅读取 `JOIN frame_batches fb ON fb.batch_id = d.batch_id AND fb.is_active = 1` 下 `filtered_reason IS NULL` 的有效检测框；
     2. 先清空受影响 `(frame_id, target_id)` 活跃框的 `suppressed_by`，再按优先级执行 IoU 合并（默认 `nms_iou = 0.50`）：
        - 若参与比较的两框均有有效 `confidence` 且来自同规格模型：置信度高者优先；
        - 否则（无置信度或跨模型不可比）：未触内部切片边（`touches_tile_edge = 0`）优先；
        - 次之按框面积 `w * h` 较大者优先；
        - 确定性兜底：`tile_index ASC, detection_id ASC`。
     3. 回写被抑制框 `suppressed_by = winner.detection_id`，同步重算并更新该帧的 `inference_status`、`has_partial_coverage` 与 `hit_target_count`。
   - **幽灵抑制防线**：旧批次 A 作废且新批次 A 终败时，旧 A 已退出 `is_active = 1` 集合，本次重算立刻恢复同帧切片 B 上被旧 A 抑制的有效框。

### 4.4 解析器契约与 `target_view_judgments` 严格三态聚合

1. **严格结束态与不可信输入校验**：
   - 响应必须同时满足：`HTTP 200`、`choices` 非空且 **`choices[0].finish_reason == "stop"`**。任何 `length`（截断）、`content_filter`（拒答）、`null`/未知结束原因均按批次失败处理并触发重试，绝不将后半段未输出类别误判为阴性。
2. **可插拔解析器（`inference/parsers/`）**：
   - `wevisone_token`：阶段 0 用真实无人机帧锁定精确 token 语法、空结果 `None` 表达、穷举列表语义与异常边界，固化为自动化测试夹具；
   - `json_bbox`：严格 JSON 解析（支持去代码块围栏但严格校验字段类型与 4 元坐标）；若协议采用穷举检测列表，必须在阶段 0 验证其对多目标完整输出与显式空列表的可靠性；
   - `json_cls`：面向 `CLASSIFICATION` 模式，要求严格 JSON 显式给出批内**每一个 `target_id`/名称**的布尔值，漏答任一目标直接判批次失败。
3. **批内判定写入规则（`FILTERED_ONLY` 保守归入 `UNJUDGED`）**：
   - **批次正常成功（`finish_reason == "stop"` 且语法校验通过）**：
     - 某 `target_id` 存在 `>= 1` 个有效未过滤框（或分类为 `true`）→ `status = 'POSITIVE'`, `reason = NULL`（若同目标同时存在被护栏过滤框，可记录 `reason = 'HAS_FILTERED_EXTRA'` 供详情页提示，不影响 `POSITIVE`）；
     - 某 `target_id` 无有效框，但存在 `>= 1` 个被护栏过滤框（`TOO_SMALL`/`FULL_TILE_BOX`/`FULL_IMAGE_BOX`/`INVALID_COORDS`）→ **`status = 'UNJUDGED'`, `reason = 'FILTERED_ONLY:<去重原因列表>'`**（绝不写成 `NEGATIVE`）；
     - 某 `target_id` 在完整覆盖响应中既无有效框也无被护栏过滤框 → `status = 'NEGATIVE'`, `reason = NULL`。
   - **批次终态失败（重试耗尽，状态置 `FAILED`）**：
     - 批内所有 `target_id` 写入 `status = 'UNJUDGED'`, `reason = '<error_code>'`（如 `TIMEOUT` / `HTTP_5XX` / `PARSE_ERROR` / `TRUNCATED` / `CONTENT_FILTER`）。
4. **帧级 `(frame_id, target_id)` 完整网格聚合公式**：
   对任务冻结快照中的每一个选中 `target_id` 及每一个计划视图 `tile_index ∈ [0, num_tiles - 1]`，经 `JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1` 读取判定（无对应记录视同 `UNJUDGED`）：
   - 设 `pos_cnt` = `POSITIVE` 视图数，`neg_cnt` = `NEGATIVE` 视图数，`total_views = num_tiles`；
   - `pos_cnt >= 1` → 帧级结论为 **`PRESENT (1)`**；若 `pos_cnt + neg_cnt < total_views`（含任意视图失败、未跑或 `FILTERED_ONLY`），标记 `has_partial_coverage = 1`；
   - `pos_cnt == 0` 且 `neg_cnt == total_views` → 帧级结论为 **`ABSENT (0)`**；
   - 其余情况 → 帧级结论为 **`UNJUDGED`（CSV 留空 `""`）**，绝不写成 `0`。
   - **框检测一致性断言**：`DETECTION` 模式下，任何帧级结论为 `PRESENT (1)` 的 `(frame_id, target_id)` 必须存在 `>= 1` 条活跃有效检测框（`filtered_reason IS NULL AND suppressed_by IS NULL`），导出自检强制核验。

### 4.5 单活任务状态机、按组分批、全路径 CAS 并发调度与双向恢复（`scheduler/`）

1. **按组确定性分批与精确请求量估算（`batching.py`）**：
   - 将选中目标按 `(group_name ASC, target_id ASC)` 排序，每个业务分组内部按 `batch_size` 顺序切块生成 `batch_plan`；
   - 估算接口直接调用同一 `build_batch_plan(targets, batch_size)` 函数，总批次数 = `len(batch_plan)` = `sum(ceil(N_g / batch_size))`（绝不使用全局 `ceil(N / batch_size)`），向页面清晰拆列：原始抽帧上界、单帧视图数、单视图实际批次数、最大预计请求量（并提示去重过滤后实际执行量通常更低，重试开销另计）。
2. **单活任务状态机与停稳态变更约束（`state_machine.py`）**：
   - 数据库局部唯一索引 `uq_tasks_single_active` 在 `BEGIN IMMEDIATE` 内硬保证全库最多仅 1 个 `PREPROCESSING` / `RUNNING` 任务；任何 `start`/`resume`/`pause`/`cancel` 均在单写事务内校验当前状态、更新状态并递增 `run_epoch = run_epoch + 1`。
   - **状态转换契约**：
     - `start` / `resume`：仅允许 `QUEUED`/`PAUSED`（且无其他活任务）→ `PREPROCESSING`（尚有未完成视频抽帧）或 `RUNNING`；若原因为 `ALL_ENDPOINTS_UNAVAILABLE`，恢复时同步重置任务内启用节点的内存冷却态；若磁盘低于 `min_free_disk_gb` 则拒绝恢复并返回明确错误；
     - `pause`：`PREPROCESSING`/`RUNNING` → `PAUSED`（`run_epoch += 1`），取消在途 HTTP/子进程任务并批量回收本任务 `RUNNING` 租约（递增 `lease_version`，`attempt_id = NULL`，**计入 `reclaim_count` 不计入 `retry_count`**）；
     - `cancel`：任意非终态 → `CANCELLED`（`run_epoch += 1`），回收租约并丢弃所有迟到回调；
     - **`append-targets` / `retry-failed` / `rerun-endpoint`**：**仅允许在任务停稳态（`PAUSED`/`COMPLETED`/`COMPLETED_WITH_FAILURES`）调用**（运行中调用返 `409 CONFLICT` 提示先暂停）。所有变更在单写事务内按稳定键幂等去重：
       - `append-targets`：跳过已在 `snapshot_json.targets` 中的 `target_id`，递增 `plan_version`，从 `max(batch_index) + 1` 追加新批次，为所有 `RETAINED` 帧补建新 `frame_batches`，递增受影响帧 `result_revision` 并重算 `inference_status`；
       - `retry-failed` / `rerun-endpoint`：将命中的活跃批次设 `is_active = 0, superseded_at = :now`（保留其原始 `status` 供审计），递增受影响帧 `result_revision`，插入新 `result_revision` 的 `PENDING` 批次（`lease_version = 0, retry_count = 0`），**同事务内立刻重算受影响帧的 NMS 与汇总状态**；完成后任务状态置回 `PAUSED` 或由用户一键启动/继续。
3. **同构节点保护与共享并发上限（`inference/limiter.py` & `dispatcher.py`）**：
   - **严禁跨模式混跑**：`DETECTION` 与 `CLASSIFICATION` 节点绝对禁止在同一任务中共存（API 直接拒绝 `400`）；
   - **默认同规格接管**：要求任务内所有节点 `(mode, parser_profile, model, max_image_edge)` 完全一致；仅当操作员显式勾选 `allow_mixed_endpoints` 时允许**同 `mode` 内**混用不同模型/解析器/缩放尺寸，前端给出口径差异提示；
   - **节点配置版本锁定**：派发前核对端点当前 `config_version`（或冻结的 `model`/`mode`/`parser_profile`/`max_image_edge`）与 `tasks.snapshot_json.endpoints` 一致；若运行间隔期间节点已被修改为其他模型，拒绝派发并在监控页标红提示；
   - **共享并发池**：每个节点在进程内拥有唯一的并发限流器（总容量 = `endpoint.max_concurrency`），主任务、模型测试台、小样试测与连通测试共享上限；当主任务运行时，为测试台/小样设上限（最多占用 `max(1, floor(max_concurrency * 0.25))` 或在 `max_concurrency == 1` 时排队），避免交互测试打爆 5090D2 或饿死主任务；
   - **按帧/视图亲和派发（作为优先级）**：每个健康节点优先消耗已认领视图 `owned_views[E]` 的 `PENDING` 批次；有空闲槽位时优先认领**已有部分批次完成的帧（加速重启/断点帧完工进入复核）**，其次按 `frame_id ASC` 认领新视图；尾部拖尾或节点故障接管时允许工作窃取偏离亲和。请求固定「图像在前、目标批次提示在后」以配合 vLLM APC（实际收益以阶段 0 实测为准）。
4. **全路径租约代次 CAS（彻底消除迟到回调污染）**：
   - **获取租约**（单写事务，先校验父任务 `status = 'RUNNING' AND run_epoch = :run_epoch`）：
     ```sql
     UPDATE frame_batches
     SET status = 'RUNNING',
         lease_version = lease_version + 1,
         attempt_id = :attempt_id,
         endpoint_id = :endpoint_id,
         endpoint_config_ver = :config_version,
         leased_at = :now,
         updated_at = :now
     WHERE batch_id = :batch_id
       AND is_active = 1
       AND status = 'PENDING';
     ```
   - **单次尝试成功提交**（单写事务）：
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
       AND attempt_id = :attempt_id
       AND status = 'RUNNING'
       AND is_active = 1;
     ```
     仅当 `rowcount == 1` 才写入 `detections`、`target_view_judgments` 并重算该帧跨块 NMS 与汇总状态；`rowcount == 0` 立即回滚丢弃。
   - **单次尝试失败回调（自动重试 / 终态失败 / 单尝试超时回收）**（单写事务，**与成功路径同一 CAS 条件**）：
     - 若 `retry_count + 1 <= max_retries`（进入自动重试回池）：
       ```sql
       UPDATE frame_batches
       SET status = 'PENDING',
           lease_version = lease_version + 1,
           attempt_id = NULL,
           endpoint_id = NULL,
           leased_at = NULL,
           retry_count = retry_count + 1,
           error_code = :error_code,
           error_message = :error_message,
           updated_at = :now
       WHERE batch_id = :batch_id
         AND lease_version = :lease_version
         AND attempt_id = :attempt_id
         AND status = 'RUNNING'
         AND is_active = 1;
       ```
     - 若 `retry_count + 1 > max_retries`（终态失败）：
       ```sql
       UPDATE frame_batches
       SET status = 'FAILED',
           retry_count = retry_count + 1,
           error_code = :error_code,
           error_message = :error_message,
           raw_response_excerpt = :excerpt,
           finished_at = :now,
           updated_at = :now
       WHERE batch_id = :batch_id
         AND lease_version = :lease_version
         AND attempt_id = :attempt_id
         AND status = 'RUNNING'
         AND is_active = 1;
       ```
       仅当 `rowcount == 1` 时才写入该批次全部目标的 `UNJUDGED` 判定、重算该帧汇总状态并更新节点连续错误计数；**`rowcount == 0` 意味着该尝试已被回收或接管，直接丢弃，既不写库也不推高节点失败计数/冷却**。
   - **批量租约回收（节点冷却 / 任务暂停 / 取消 / 启动对账）**（单写事务）：
     ```sql
     UPDATE frame_batches
     SET status = 'PENDING',
         lease_version = lease_version + 1,
         attempt_id = NULL,
         endpoint_id = NULL,
         leased_at = NULL,
         reclaim_count = reclaim_count + 1,
         updated_at = :now
     WHERE task_id = :task_id
       AND (:endpoint_id IS NULL OR endpoint_id = :endpoint_id)
       AND status = 'RUNNING'
       AND is_active = 1;
     ```
     批量回收递增 `lease_version`、清空 `attempt_id`、仅计入 `reclaim_count`（不扣真实重试预算）；下一次派发时才生成新 `attempt_id`。
5. **节点冷却代次、全冷却暂停与启动双向对账（`recovery.py`）**：
   - 每个节点维护单调递增 `health_epoch`：仅当失败回调同时满足 DB `rowcount == 1` 且尝试发出时的 `health_epoch == current_health_epoch` 时，才累进连续失败计数或触发冷却（默认 60 秒）；冷却到期且任务仍处于 `RUNNING`（存在其他健康节点维持运行）时，递增 `health_epoch` 并仅放行 1 个半开探测批次，成功恢复全并发、失败重新冷却；
   - 若任务内**所有启用节点均不可用**，任务立刻转 `PAUSED（ALL_ENDPOINTS_UNAVAILABLE）`（避免半开探测无主任务派发路径的死锁）；操作员修复节点并点击“继续”时清空冷却、递增 `health_epoch` 与 `run_epoch` 恢复执行；
   - **低磁盘保护与 `ENOSPC` 容错**：每 10 秒及抽帧/导出前检查可用空间 `< min_free_disk_gb`（默认 10 GB）自动暂停；实际写入遇 `ENOSPC` 时立即清理暂存目录，记录内存态致命告警（即便此时 SQLite 也暂不可写，仍通过 `/api/system/status` 返回明确“磁盘已满”并阻止继续派发）；
   - **服务启动双向对账**（先于路由开放执行）：
     1. 清空 `tmp/`、`playground_tmp/` 及残留的 `exports/.staging-*`；
     2. 扫描 `frames/<task_id>/`，删除未对应到 `preprocess_status = 'RETAINED'` 的孤立文件；
     3. 核查非归档/未取消任务中 `preprocess_status = 'RETAINED'` 的记录在磁盘上的物理文件是否存在且可读：缺失或损坏则标记为 `MISSING_FILE`（剔除派发与导出，并在界面显式告警）；
     4. 批量回收所有滞留 `RUNNING` 租约（递增 `lease_version`、`attempt_id = NULL`、`reclaim_count + 1`）；
     5. 将重启前处于 `PREPROCESSING` / `RUNNING` 的任务统一置为 `PAUSED（SERVER_RESTARTED）` 并递增 `run_epoch`，页面顶部显式提示由操作员一键继续。

### 4.6 独立模型测试台（`playground/`）与任务内小样试测

1. **严格隔离与坐标一致性**：
   - 严禁写入正式 9 张业务表（仅只读 `endpoints` / `secrets.json` 及可选读取 `targets` 草稿）；
   - **单图上传 EXIF 方向烘焙**：接收到图片后限制解码像素上限（`Image.MAX_IMAGE_PIXELS = 100_000_000`），执行 `ImageOps.exif_transpose(img)` 并转 RGB 剥离 EXIF 另存为标准 JPEG，确保手机/航拍含 EXIF 方向 6/8 照片的预览图与送模型坐标 1:1 对齐；
   - **视频上传**：流式落盘（单图 ≤ 30 MB，单视频 ≤ 500 MB），按 `interval_sec`（默认 `2.0`）与 `max_frames`（默认 `8`，上限 `30`）复用正式 `ffmpeg` 旋转烘焙提取器抽帧；
   - 支持 `FREE_PROMPT`（自由提示词）与 `TARGET_SIMULATION`（完整复用 `prompts.py`、`tiling.py`、`parsers/`、`guardrails.py`、`NMS`），支持多节点并排并发对比（共享节点并发信号量）。
2. **容量预算与并发清理保护**：
   - `playground_tmp/` 总容量上限（默认 2 GB）与活跃会话上限（默认 5 个），超限时自动优先淘汰最早的非运行中会话，若全在运行中则返回 `429/507` 提示稍后重试；
   - 每个会话维护引用计数 `active_ops`：`/run` 与帧读取期间加锁保护，TTL 定时清理（2 小时）或手动 `DELETE` 仅先标记 `deleting` 拒绝新请求，等在途操作结束后安全删目录；
   - `GET /api/playground/sessions/{sid}/frames/{fname}` 严格校验 `fname` 在该会话已登记帧清单中，拒绝任何跨会话或非法文件名；任务内小样试测（5–10 帧）复用同样隔离机制，抽帧前重新校验服务器视频路径白名单。

### 4.7 双模式快照导出与 CVAT 对接（`export/`）

1. **实体帧保护、流式快照与原子发布**：
   1. 校验磁盘剩余空间 ≥ `min_free_disk_gb`；
   2. 在进程内为 `task_id` 递增 `active_exports[task_id]` 引用保护（期间 `DELETE /api/tasks/{id}` 返回 `409 CONFLICT` 阻止并发删任务/清帧），`try ... finally` 确保任何异常都释放保护并清理 `.staging-<export_id>/`；
   3. 开启 SQLite 单一读事务锁定 WAL 快照，按帧分页（如每次 500 帧）流式读取未人工删除的 `RETAINED` 帧、经 `frame_batches.is_active = 1` 关联的判定与有效检测框，避免数十万条判定一次性撑爆内存；
   4. 按导出模式筛选：
      - **`CVAT_PREANNOTATION`（默认）**：纳入 `deleted_by_user == 0` 且至少有 1 个所选目标帧级结论为 `PRESENT (1)` 的帧；凡该帧存在任一所选目标为 `UNJUDGED`（含 `FILTERED_ONLY`）或 `has_partial_coverage == 1`，均写入 `incomplete_review.csv` 明细；
      - **`STRICT_COMPLETE`（模型全覆盖严格包）**：仅纳入 `deleted_by_user == 0`、**全部所选目标在所有计划视图均已完成模型判定（零 `UNJUDGED`、零 `FILTERED_ONLY`、无缺行）**且至少命中 1 个所选目标的帧；并在 `README.txt` 中如实声明该模式保证模型覆盖完整性，是否直训仍取决于人工复核/CVAT 精修；
   5. 类别映射与分片：
      - 勾选「忽略 0 命中目标」（默认开）时，仅将本次导出集中命中 ≥ 1 帧的目标编排 `yolo_class_id`（0-based）与 `coco_category_id`（1-based）；`class_map.json` 同步输出 `exported_classes`、`omitted_zero_hit_targets` 与 `split_algorithm_version: "video-sha256-mod10-v1"`；
      - 划分模式：`NONE`（整包导入 CVAT，`split = "all"`）或 `VIDEO_HASH_80_20`（`int(video_sha256[:8], 16) % 10 < 8` → `train`，否则 `val`；单视频全进 `train` 并在 `README.txt` 注明实际分片分布）；
   6. 构建 `.staging-<export_id>/` 产物：
      - `images/<file_name>`（同盘 `os.link` 不可变原图，跨盘 `EXDEV` 回退 `shutil.copy2`）；
      - `labels.csv`（严格 `1`/`0`/空）、`sources.csv`（含未知 PTS 显式空值）、`class_map.json`、`README.txt`；
      - `incomplete_review.csv`（CVAT 预标注模式生成）；
      - 框检测模式生成：`annotations_coco.json`（若分片则另生成 `annotations_coco_train.json` / `annotations_coco_val.json`，`README.txt` 明确标注各 JSON 对应图像集合）、`yolo/` 目录（含 `data.yaml`、`images/`、`labels/*.txt`）及可直接上传 CVAT 的 **`cvat_yolo_ultralytics.zip`**（与阶段 0 实测验证的写入模块 100% 复用同一代码）；
   7. 执行导出自检（图像文件存在且与 CSV/COCO/YOLO 帧集一致、框检测下所有 `PRESENT` 均有 `>= 1` 合法框、所有坐标在 `[0, W] × [0, H]` 内），通过后 `os.replace` 原子发布至 `exports/export-<YYYYMMDD-HHMMSS>-<short_id>/`。

---

## 5. HTTP API 契约总览

所有接口挂在 `/api` 前缀下，JSON 统一返回 `{"error_code": "...", "message": "...", "detail": ...}`；所有 `POST`/`PUT`/`DELETE` 经同源 `Origin`/`Referer` + `X-Requested-With: frame-labeler` 校验。

| 分组 | 方法与路径 | 核心职责与关键约束 |
|---|---|---|
| **系统与生命周期** | `GET /api/health` | 返回 `{"service": "frame-labeler", "version": "...", "pid": 1234}` |
| | `GET /api/system/status` | 服务状态、绑定地址、数据目录、磁盘余量/阈值、活跃任务与 `ENOSPC` 告警 |
| | `POST /api/system/shutdown` | 暂停活跃任务、回收在途租约、WAL checkpoint 后退出服务 |
| **设置与目录** | `GET /api/settings` / `PUT /api/settings` | 读写白名单目录、磁盘阈值、抽帧/坏帧/去重/分批/护栏默认配置 |
| | `GET /api/fs/browse?path=...` | 白名单内服务器目录树浏览与视频统计 |
| **模型节点池** | `GET /api/endpoints` / `POST /api/endpoints` | 列出/新增节点（返回 `has_api_key`、`config_version`、`archived`，不回传明文） |
| | `PUT /api/endpoints/{id}` | 修改节点（递增 `config_version`，改 `base_url` 先删旧密钥再更新库） |
| | `POST /api/endpoints/{id}/archive` / `DELETE /api/endpoints/{id}` | 归档退役；被历史任务引用时 `DELETE` 返 `409` 引导归档 |
| | `POST /api/endpoints/{id}/test` | 连通性测试（共享节点并发上限，返回细化错误原因） |
| **对象库** | `GET /api/targets` / `POST /api/targets` / `PUT /api/targets/{id}` | 按分组/归档查询、新增、编辑（`target_id` 不可变） |
| | `POST /api/targets/import` / `GET /api/targets/export` | UTF-8 CSV/TXT 批量导入（含冲突报告）与导出 |
| **模型测试台** | `POST /api/playground/upload` | 流式上传图（自动 EXIF 烘焙）或视频抽帧，受总容量与会话上限保护 |
| | `POST /api/playground/run` | 并发调用 1..N 节点（共享限流 + 会话保护锁），返回框、过滤原因、耗时与纯文本 |
| | `GET /api/playground/sessions/{sid}/frames/{fname}` | 仅允许读取会话登记帧清单内的图像 |
| | `DELETE /api/playground/sessions/{sid}` | 标记删除并等待在途完成后清理会话 |
| **任务与试测** | `POST /api/tasks/estimate` | 扫描勾选目录并按实际 `len(build_batch_plan)` 估算请求量 |
| | `POST /api/tasks/sample-test` | 复验白名单后从勾选视频抽 5–10 帧隔离试测 |
| | `GET /api/tasks` / `POST /api/tasks` / `GET /api/tasks/{id}` | 任务列表 / 建任务冻结快照（拒绝跨模式混选） / 详情 |
| | `DELETE /api/tasks/{id}` | 删除停稳态任务（若该任务正在导出返 `409`） |
| | `POST /api/tasks/{id}/start` \| `pause` \| `resume` \| `cancel` | 单活任务状态机控制（DB 唯一约束互斥，递增 `run_epoch`） |
| | `POST /api/tasks/{id}/retry-failed` \| `rerun-endpoint` \| `append-targets` | 仅停稳态允许（运行中返 `409`），单事务推进活跃集合与重算 NMS |
| | `GET /api/tasks/{id}/monitor` & `GET /api/tasks/{id}/events` | 漏斗、视频状态、节点速率/并发/冷却/报错（轮询 + SSE） |
| **复核与删错** | `GET /api/tasks/{id}/frames` / `GET /api/tasks/{id}/frames/{fid}` | 多维组合筛选分页列表 / 帧详情（含有效框、过滤框、批次来源、修订号） |
| | `GET /api/tasks/{id}/frames/{fid}/image` | 读取不可变原图（支持 `?thumb=320` 加速网格） |
| | `POST /api/tasks/{id}/frames/delete` / `restore` | 单帧或批量标记 `DELETED_BY_USER` 及撤销恢复 |
| | `POST /api/tasks/{id}/frames/{fid}/mark-reviewed` | 必传 `{"expected_revision": int}`，过期返 `409` 要求刷新 |
| **联合导出** | `POST /api/tasks/{id}/exports` / `GET /api/tasks/{id}/exports` | 触发受保护快照导出（切换 CVAT 预标注 / 模型全覆盖严格包）与历史查询 |

---

## 6. 轻量 Web 前端设计（5 个页面）

1. **安全与交互底线**：零构建工具；禁用 `innerHTML` 拼接任何模型输出/路径/类别名，全部纯文本转义渲染；`api.js` 自动注入 `X-Requested-With: frame-labeler`。
2. **坐标一致的画框组件（`bbox_viewer.js`）**：`<svg viewBox="0 0 W H">` 叠层直接绘制落盘像素坐标框，支持切换显示被护栏过滤灰框与类别高亮；`actual_pts_ms` 为 `NULL` 时明确显示 `PTS 未知`。
3. **五页面职责**：
   - **设置页**：节点池管理（含归档退役、配置版本提示、连通测试）、白名单目录、默认参数、服务绑定地址/磁盘监控与“停止服务”；
   - **对象库页**：分组导航、搜索、编辑/归档、200+ CSV/TXT 导入预览与导出；
   - **模型测试台**：上传单图/短视频、自由提示词 / 目标识别模拟 + 切块选项、多节点并发并排对比与带框预览；
   - **任务与试测页**：目录树勾选、对象分组多选、同模式/同规格校验警示、按实际分批数估算总请求量、5–10 帧小样试测抽屉、创建/启动与历史管理；
   - **进度、复核与导出页**：顶部重启恢复横幅与处理漏斗/节点状态条；中部网格+大图复核区（`←/→`、`Delete/X`、`Z` 撤销、批量勾选、修订过期 409 自动提示刷新）；导出面板（切换 CVAT 预标注 / 模型全覆盖严格包、查看生成路径含 `cvat_yolo_ultralytics.zip`）。

---

## 7. Ubuntu 22.04 / 24.04 双击启动器设计

1. **安装脚本（`scripts/install_ubuntu.sh`）**：
   - 校验 Ubuntu 22.04 / 24.04、`python3 >= 3.10`、`python3-venv`、`ffmpeg`、`ffprobe`；缺失时给出精确 `sudo apt install` 命令退出；
   - 初始化 `.venv` 与依赖，写入 `~/.config/frame-labeler/launcher.env`（默认 `HOST=127.0.0.1`、`PORT=8765`、`DATA_DIR=$HOME/frame-labeler-data`，并在注释中给出受控内网绑定指定网卡 IP + `ufw` 放行网段命令）；
   - 安装 `~/.local/share/applications/frame-labeler.desktop` 与 `~/Desktop/frame-labeler.desktop`。
2. **启动脚本（`scripts/launch_frame_labeler.sh`）**：
   - 根据 `HOST` 计算探测与打开地址 `PROBE_HOST`：当 `HOST` 为 `0.0.0.0` 或 `::` 时取 `127.0.0.1`，否则取 `$HOST`（保证绑定指定单网卡 IP 时能正确复用已运行实例）；
   - 探测 `http://$PROBE_HOST:$PORT/api/health`：
     - 返回 `service == "frame-labeler"` → 直接 `xdg-open http://$PROBE_HOST:$PORT`；
     - 端口被其他服务占用 → 弹窗（`zenity --error` / `notify-send`）报端口冲突与配置/日志路径；
   - 使用 `flock -n 9` 抢占 `<data_dir>/frame-labeler.lock`：
     - 抢锁成功：后台拉起持有锁文件描述符的 `uvicorn`，轮询 `/api/health` 最长 20 秒，就绪后打开浏览器，失败弹窗展示日志尾部；
     - 并发双击竞争失锁：等待轮询 `/api/health` 最长 20 秒，就绪后直接打开浏览器，超时再弹窗提示日志路径。

---

## 8. 阶段 0 前置验证方案与自动化测试矩阵

### 8.1 阶段 0 编码前摸底（锁定两大外部契约）

1. **5090D2 `WeVisOne-VL-4B` 真实实测（`scripts/phase0_probe_model.py`）**：
   - 使用 6–10 张真实无人机抽帧（覆盖单小目标、多目标、清晰阴性、平场极小目标、暗光、相似连帧）；
   - 实测锁定：`wevisone_token` 精确语法与空结果表达、`finish_reason` 截断/拒答行为、批内穷举语义、推荐 `batch_size` 与整图/`2×2`/`3×3` 召回对比、黑帧局部对比度过滤开关对照、开启 vLLM APC 的整帧完成速率（帧/分、P95）与网络带宽。
2. **CVAT 最小往返样包实测（`scripts/phase0_verify_cvat_pack.py`）**：
   - 构造含同名不同目录视频唯一文件名、中文类别名、0 命中类别、完整帧与缺标帧的最小样包，在目标 CVAT 版本中实测验证 `COCO 1.0` 单 JSON 与 `cvat_yolo_ultralytics.zip` 导入（检查图片关联、类别 ID、框数与像素对齐），锁定写入器模块供阶段 2 直接复用。

### 8.2 自动化单元测试与集成测试矩阵

| 测试域 | 核心覆盖场景 |
|---|---|
| 安全、CSRF 与密钥 | 白名单为空拒绝、`..` 与 symlink 逃逸、跨站 `Origin` / 缺 `X-Requested-With` 返 403、`secrets.json` 权限 `0600`、改 `base_url` 各步骤中断均 fail-closed、引用节点删返 409、日志脱敏 |
| 数据库迁移与外键 | 无 `executescript` 原子迁移、中途中止回滚可重跑、高版本库拒启、单活任务并发 `start`/`resume` 互斥、`duplicate_of` 跨任务删源不报错且保留 `duplicate_of_file_name`、子表复合外键拦错配 |
| 媒体、换源与坏帧 | `attached_pic` 排除、非零起点 VFR 与 4 方向旋转烘焙、等长同 `mtime` 改源及抽帧中换源标 `SOURCE_CHANGED`、重抽复用 `frame_id`、平场极小目标不被坏帧过滤误杀、dHash 确定性与任务/全局隔离 |
| 切片、解析与护栏 | 先切片局部裁剪再平移、`FULL_TILE_BOX` 默认 0.95 与设 0 关闭、`finish_reason != "stop"` 拒收、`FILTERED_ONLY` 记 `UNJUDGED`、跨块 NMS 优先级与无置信度降级 |
| 全路径 CAS 与重跑 | A 迟到成功/迟到超时/迟到 429/重复失败均被 CAS 丢弃不伤 B 与节点状态、冷却回池不扣 `retry_count`、全冷却停 `PAUSED` 可手动继续、A 作废且新 A 终败时 B 立即恢复显示、停稳态外追加/重跑返 409 |
| 测试台与估算 | 单图 EXIF 方向 6/8 对齐、四路并发共享每节点信号量不超 cap、TTL/手动清理保护在途会话、40 组×5 类（`batch_size=10`）估算为 40 批并与实际计划一致 |
| 复核、恢复与双模式导出 | 陈旧页 `mark-reviewed` 带旧 `expected_revision` 返 409、启动双向对账（清孤儿 + 标 `MISSING_FILE` + 回收租约 + 统一 `PAUSED`）、导出期间删任务返 409、A 阳性+B 仅过滤框在预标注入 `incomplete_review.csv` 且在严格包排除、COCO/YOLO ZIP 契约校验 |
