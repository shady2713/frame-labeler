# frame-labeler

面向无人机实拍视频的独立本地 Web 工具，提供模型测试台（上传图片/视频实时验证模型识别效果），以及本地视频抽帧、黑帧过滤、画面去重、多 OpenAI 协议视觉模型并行预标注（支持 200+ 目标分批调度）、可视化看图删错与直通 CVAT 的多目标导出。

- 目标平台：Ubuntu 22.04 / 24.04 LTS（桌面双击启动，浏览器操作，零命令行）
- 依赖边界：独立单体工具，不依赖 DeepSeek Harness（DSH）

## 文档索引

| 路径 | 说明 |
|---|---|
| `docs/REQUIREMENTS.md` | 需求规格（唯一权威基线，v1.2） |
| `docs/TECHNICAL_DESIGN.md` | 详细技术方案（v1.2 对应设计：架构、SQLite 9 表 DDL、状态机与契约） |
| `docs/FEATURE_LIST.md` | 详细功能单与阶段验收清单（v1.2） |
| `docs/IMPLEMENTATION_PLAN.md` | 实施计划、核心数据契约真值表与首批可领取工单（v1.2） |
