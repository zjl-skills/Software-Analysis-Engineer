# 架构决策

V1 启动前，用户确认四项决策均采用 A。

| 决策 | 采用方案 |
|---|---|
| 执行环境 | Python 3.10+ 独立 CLI，核心使用标准库。Windows 首验，核心避免宿主专用 API。工程文档解析为可选能力 |
| 存储 | V1 使用版本化 JSON，V4 引入 SQLite 并验证历史导入 |
| 协作 | V5 先实现并校验统一协议，再优先验证 Codex 适配器。任务包与结果导入使用同一协议 |
| 发布 | `software-embedded-analysis/` 可独立发布。仓库保留测试、开发方案和验收记录 |

分析内容的语义由 Skill 工作流负责。CLI 执行确定性操作，并为结论提供实际读取的证据。发布目录采用 `SKILL.md`、`references/`、`scripts/`、`assets/` 与 `agents/openai.yaml` 布局。
