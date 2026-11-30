# Software & Embedded Software Analysis Engineer

面向现有软件和嵌入式工程的只读分析 Skill，用于接手项目、定位代码入口、梳理模块职责和核对设计依据。V1.1.1 需要 Python 3.10 或更新版本，支持阅读、分析、追踪和审查四种模式，分析级别从 L1 文件职责到 L5 端到端行为。可生成项目分析、软件架构和自定义 Markdown 报告，事实和推断附有源文件定位和摘录。

V1.1.1 支持 Windows 8.3 短路径及常规和扩展 UNC 路径，保留句柄身份和重解析点校验。Windows、Linux 和 macOS 的 Python 3.10–3.12 验收矩阵共 18 组，全部通过。 [V1.1.1 验收报告](docs/acceptance/v1.1.1-report.md) · [验收 CI](https://github.com/zjl-skills/Software-Analysis-Engineer/actions/runs/45931680814)

## V2.1-A 开发预览

`v2.1.0-a.1` 交付结构分析的数据契约和内部接口。它包含严格 Schema、稳定 ID、不可变结果与独立证据和结论版本、完整性收据、只读查询，以及解析器和工作进程接口。命令行仍使用 V1.1.1。实际解析器、平台隔离、依赖分析和报告集成由后续阶段交付。 [架构设计](docs/design/v2.1-a-architecture.md) · [验收计划](docs/acceptance/v2.1-plan.md)

## 在 Codex 中使用

将整个 `software-embedded-analysis/` 目录复制到用户的 `~/.agents/skills/`。仅在某个 Git 仓库中使用时，可复制到该仓库根目录的 `.agents/skills/`。 [Skill 入口](software-embedded-analysis/SKILL.md) · [Codex 加载路径](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)

在 Codex 中调用 `$software-embedded-analysis`，并提供待分析项目的路径和目标。

~~~text
$software-embedded-analysis 分析 D:\projects\example 的启动流程和模块边界。先给出分析范围和计划，确认后生成软件架构文档。
~~~

## 命令行快速开始

在本仓库根目录运行以下 PowerShell 命令，将 `$project` 改为实际项目路径。每次 `scan` 都需要一个尚不存在的 `$run`，且两条路径不能互相包含。

~~~powershell
$cli = './software-embedded-analysis/scripts/analyze.py'
$project = 'D:\projects\example'
$run = './.analysis-runs/example'

python -B $cli --help
python -B $cli tools
python -B $cli scan --root $project --run $run
python -B $cli status --run $run
~~~

`scan` 清点文件，返回技术栈、项目类型、构建配置、链接脚本和入口候选。大工程可用 `--max-entries` 调整清点上限。用 `propose` 提交计划，用户确认后用 `confirm` 记录决策，再用 `read` 读取资料和收集证据，最后用 `report` 校验引用并生成已选的交付物。 [完整命令](software-embedded-analysis/references/workflows/project-analysis.md) · [计划 JSON 示例](software-embedded-analysis/references/workflows/decision-gate.md) · [报告 JSON 示例](software-embedded-analysis/references/analysis/evidence-and-reports.md)

在同一运行目录用 `status` 查看决策和发布记录，加 `--audit` 查看审计记录。既有 V1 记录可以直接查看和续用。`run.json` 可能包含源文件摘录和工程路径，应保存在你控制的目录中。报告保存在 `reports-<决策编号>/`。上例用 Git 忽略的 `.analysis-runs/` 保存外部工程的运行数据。分析本仓库时，把 `$run` 指向仓库外的新目录。

## 可选文档解析

源码和纯文本读取只需 Python 标准库。读取 PDF 文本层、DOCX、XLSX 和 PPTX 时，可以创建虚拟环境并安装对应解析依赖。`tools` 显示命令位置和可导入的模块线索。旧版 Office、扫描件和图片需用户提供转换或 OCR 副本。 [支持的格式、定位和 OCR 示例](software-embedded-analysis/references/documents/reading.md)

~~~powershell
python -m venv .venv
$analysisPython = '.\.venv\Scripts\python.exe'
& $analysisPython -m pip install -r software-embedded-analysis/requirements-documents.txt
& $analysisPython -B ./software-embedded-analysis/scripts/analyze.py tools
~~~

用 `& $analysisPython` 代替 `python` 运行 CLI 和测试，即可使用已安装的解析依赖。

## 开发与验收

~~~powershell
python -B -X utf8 -m unittest discover -s tests -v
python -B -X utf8 -m unittest discover -s tests -p 'test_v21*.py' -v
python -B -X utf8 tests/acceptance/run_wsgiref.py
~~~

缺少可选依赖时，相应格式的集成测试会跳过。使用装齐解析依赖的解释器可运行文档用例。`wsgiref` 样例独立安装 Skill 并验证从扫描到报告输出的流程。开发环境安装 PyYAML 后，可用 `python -B tests/check_structure.py` 验证 Skill 元数据、引用及 Python 3.10 语法。 [GitHub Actions](.github/workflows/v1-validation.yml)

[V1.1 基线审查](docs/acceptance/v1.1-review.md) · [V1.1 验收计划](docs/acceptance/v1.1-plan.md) · [V1.1 验收报告](docs/acceptance/v1.1-report.md) · [V1 验收报告](docs/acceptance/v1-report.md) · [wsgiref 样例报告](docs/acceptance/v1-wsgiref-architecture.md) · [架构决策](docs/design/architecture-decisions.md) · [变更记录](CHANGELOG.md)

## 许可证

[Apache License 2.0](LICENSE)
