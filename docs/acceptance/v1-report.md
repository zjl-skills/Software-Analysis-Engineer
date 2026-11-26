# V1 阶段验收报告

实施和实测通过，等待用户确认。验收日期为 2026 年 11 月 26 日，首验平台为 Windows x64。下一阶段在本报告获得确认后启动。

## 功能验收

| 编号 | 结果 | 验收证据 |
|---|---|---|
| V1-01 | 通过 | Skill 通过本机官方结构校验。独立样例将发布目录复制到临时目录，从仓库外实际调用 CLI |
| V1-02 | 通过 | 自动化用例验证入口、构建清单及 MCU/RTOS 混合类型候选，确认时可调整为 RTOS。独立样例识别出通用 Python 工程 |
| V1-03 | 通过 | 实读源码、Markdown、UTF-16、GB18030、PDF、DOCX、XLSX 和 PPTX。覆盖文档空页、损坏 PDF、文件丢失及依赖缺失 |
| V1-04 | 通过 | 验证四模式的独立和组合路由、L1–L5、确认编号、无效计划、重复 JSON 字段、冲突暂停和重提。只发布已选内置和自定义交付物 |
| V1-05 | 通过 | 验证事实、推断、假设和未知，拒绝伪造摘录、旧决策证据及来源已变化的引用。独立样例逐条核对 8 处出处与指纹 |
| V1-06 | 通过 | 验证项目内输出拒绝、路径越界、Windows 实际系统重解析点、模拟目录替换、失败审计、相同内容重试及历史报告保护 |
| V1-07 | 通过 | 对 Python 3.10.11 随附的 `wsgiref` 完成扫描、源码及包说明读取、初步架构分析和独立报告发布。源目录 6 个文件的 SHA-256 前后一致，产生 13 条审计事件 |

## 实际测试

| 命令与环境 | 结果 |
|---|---|
| `python -B -X utf8 -m unittest discover -s tests -v`，Python 3.10.11 | 14 项，11 项通过，3 项因当前解释器缺少 PDF、DOCX、XLSX 解析包而跳过，无失败 |
| `python -B -X utf8 -W error::SyntaxWarning -m unittest discover -s tests -v`，桌面捆绑 Python 3.12.14 | 14 项全部通过，无跳过。实际解析依赖为 pypdf 6.21.4、python-docx 1.2.0、openpyxl 3.1.5、python-pptx 1.0.2 |
| `python -B -X utf8 tests/acceptance/run_wsgiref.py`，Python 3.10.11 | 退出码 0，清点 6 个文件，验证 8 个引用，只发布一份架构文档。测试驱动提供该样例的确认决定，文件读取、哈希检查与报告生成实际执行 |
| `python -B -X utf8 <skill-creator>/scripts/quick_validate.py software-embedded-analysis` | 退出码 0，Skill 结构校验通过 |
| `git diff --check` | 退出码 0 |

独立样例报告保留源码行号、观察编号和 SHA-256。测试样例本身不启动服务器。 [wsgiref 架构报告](v1-wsgiref-architecture.md)

## 文件清单

| 变更 | 文件 |
|---|---|
| 修改 | `README.md` |
| 新增项目记录 | `.gitignore`、`CHANGELOG.md`、`docs/design/architecture-decisions.md`、`docs/acceptance/v1-plan.md`、`docs/acceptance/v1-report.md`、`docs/acceptance/v1-wsgiref-architecture.md` |
| 新增 Skill | `SKILL.md`、`agents/openai.yaml`、`requirements-documents.txt`、`assets/templates/{architecture,report}.md`、`references/workflows/{project-analysis,decision-gate}.md`、`references/analysis/{modes-and-levels,evidence-and-reports}.md`、`references/documents/reading.md` |
| 新增 CLI 实现 | `scripts/analyze.py`、`scripts/analysis_engine/{__init__,project,documents,session,reporting}.py`、`scripts/analysis_engine/config/defaults.json` |
| 新增用例 | `tests/test_v1.py`、`tests/acceptance/run_wsgiref.py` |

## 已知限制和下一阶段

- V1 的类型和入口识别基于文件结构线索，工程语义由 Skill 分析后提交。报告校验检查引用可靠性，结论与证据之间的推理仍需复核。
- V1 内置项目报告和架构报告。自定义交付使用通用证据模板。旧版 Office、扫描件和图像需授权转换或 OCR 副本，复杂版式需人工核对。
- 完整文档测试依赖包含相应解析包的解释器。本次验证覆盖 Windows。文件系统权限测试在 Windows 使用现有只读联接，目录替换用例同时通过测试替身验证。
- V2 从调用关系、数据流、控制流、状态机及并发时序开始，补充专项方法和静态分析适配。工具能力以实际发现和版本验证为准，缺失工具使用可核验的回退路径。
