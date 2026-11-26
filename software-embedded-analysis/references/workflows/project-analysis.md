# 项目分析流程

用 Python 3.10+ 运行 Skill 内的 `scripts/analyze.py`。示例使用 PowerShell，在设置路径后也可从其他目录运行。Linux 和 macOS 上使用对应的路径及环境变量语法。每条命令向标准输出写 UTF-8 JSON，错误返回退出码 2。

~~~powershell
python -B $cli tools
python -B $cli scan --root $project --run $run
python -B $cli propose --run $run --plan $plan
python -B $cli confirm --run $run --decision D001
python -B $cli status --run $run
python -B $cli read --run $run src/main.c --start 1 --end 40
python -B $cli report --run $run --findings $findings
python -B $cli status --run $run --audit
~~~

1. 确认待分析项目路径和可见资料。清点只读元数据，默认略过链接、重解析点、版本目录、常见依赖目录和构建产物目录。读取返回扫描清单中的文件，范围与确认决策一致。分类和入口是候选，打开文件后核实。
2. 按项目类型选择读法。通用软件从构建清单、应用入口、模块目录和边界接口开始。嵌入式项目核对链接脚本、启动入口、配置条件和驱动接口，涉及硬件行为时标注适用目标和待核验资料。
3. 同时识别产品、需求、系统设计、软件设计、硬件设计、开发、测试和维护资料，记录版本、适用范围和关键定位。完整分析可跨资料核对，局部任务选择相关阶段和证据。
4. 先提交计划，后执行用户确认。每次读取产生证据 ID，适宜重复小窗口，覆盖入口、边界和反向验证。CLI 按位置读取文本，函数或符号由引用该证据的结论说明。
5. 报告按已确认交付物成组生成。相同决策与内容可重试，有修订时重新确认计划并读取相关证据。运行目录的 `run.json` 保存决策、摘录、审计和发布收据。运行目录应放在受控位置，可能包含源文本和工程路径。

工作流可在任一步骤结束进程，通过同一运行目录的 `status` 恢复。部分 CLI 过程因中断而遗留 `.run.lock` 时，先核实记录中的进程已结束，再由运行目录负责人处理该锁。并发分析可用独立运行目录。
