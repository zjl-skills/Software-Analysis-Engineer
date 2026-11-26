"""软件与嵌入式软件分析 Skill 的命令行入口。"""

import argparse
import json
import sys
from pathlib import Path

from analysis_engine import __version__
from analysis_engine.documents import read_window, tool_inventory
from analysis_engine.project import AnalysisError, in_scope, inventory, is_link
from analysis_engine.reporting import publish_reports, render_reports, validate_reports
from analysis_engine.session import (
    active_decision, assert_disjoint, audit, decide, delivery_catalog, hold, load_run, propose,
    read_json, run_lock, save_json,
)


MAX_OBSERVATION_CHARS = 4_000_000


def scan(root_path, folder):
    root = root_path.resolve(strict=True)
    if not root.is_dir():
        raise AnalysisError("工程根路径须为目录")
    assert_disjoint(root, folder)
    if folder.exists():
        raise AnalysisError("扫描需要一个新的运行目录")
    discovered = inventory(root)
    run = {
        "schema_version": "1.0", "root": str(root), "inventory": discovered,
        "gate": {"status": "unconfirmed", "decisions": [], "hold_reason": None},
        "observations": {}, "observation_chars": 0, "publications": {}, "audit": [],
    }
    audit(run, "scan", "completed", root=str(root), files=len(discovered["files"]),
          directories=len(discovered["directories"]), warnings=len(discovered["warnings"]))
    folder.mkdir(parents=True)
    with run_lock(folder):
        save_json(folder / "run.json", run)
    return {"run": str(folder), "inventory": discovered, "deliverables": delivery_catalog()}


def read_observation(args, run, root, decision):
    if not in_scope(args.path, decision["plan"]["scope"]):
        raise AnalysisError(f"目标不在已确认的分析范围：{args.path}")
    if args.path not in run["inventory"]["files"]:
        raise AnalysisError(f"目标不在项目文件清单：{args.path}")
    result = read_window(root, args.path, args.start, args.end, args.encoding)
    count = sum(len(segment["text"]) + len(segment["locator"]) + 200 for segment in result["segments"]) + 500
    if run["observation_chars"] + count > MAX_OBSERVATION_CHARS:
        raise AnalysisError("本次运行的已读资料达到容量上限，请开启新运行并限定范围")
    key = f"E{len(run['observations']) + 1:06}"
    result.update({"id": key, "decision": decision["id"], "start": args.start, "end": args.end,
                   "encoding": args.encoding})
    run["observation_chars"] += count
    run["observations"][key] = result
    return result


def report(args, folder, run, root, decision):
    reports = validate_reports(run, root, decision, read_json(args.findings))
    destination = publish_reports(folder, decision["id"], render_reports(run, decision, reports))
    reviewed = sorted({
        evidence["path"] for item in reports.values() for finding in item["findings"]
        for evidence in finding["evidence"]
    })
    result = {
        "decision": decision["id"], "folder": str(destination),
        "files": [str(destination / f"report-{key}.md") for key in reports],
        "verified_sources": reviewed,
    }
    run["publications"][decision["id"]] = result
    return result


def dispatch(args, folder, run, root):
    command = args.command
    if command == "propose":
        result = propose(run, read_json(args.plan))
        return {**result, "catalog": delivery_catalog(result["plan"]["modes"])}
    if command in {"confirm", "reject"}:
        return decide(run, args.decision, "confirmed" if command == "confirm" else "rejected")
    if command == "hold":
        return hold(run, args.reason)
    decision = active_decision(run)
    if command == "read":
        return read_observation(args, run, root, decision)
    return report(args, folder, run, root, decision)


def perform(args):
    if args.command == "tools":
        return tool_inventory()
    if args.run.is_symlink() or (args.run.exists() and is_link(args.run.lstat())):
        raise AnalysisError("运行目录必须使用实际路径")
    folder = args.run.resolve()
    if args.command == "scan":
        return scan(args.root, folder)
    if args.command == "status":
        run, _ = load_run(folder)
        if args.audit:
            return run["audit"]
        return {
            "schema_version": run["schema_version"], "root": run["root"], "gate": run["gate"],
            "observation_count": len(run["observations"]), "publications": run["publications"],
        }

    with run_lock(folder):
        state = folder / "run.json"
        run, root = load_run(folder)
        detail = {key: str(value) if isinstance(value, Path) else value
                  for key, value in vars(args).items() if key not in {"run", "command"}}
        audit(run, args.command, "started", **detail)
        save_json(state, run)
        try:
            result = dispatch(args, folder, run, root)
        except (AnalysisError, OSError) as exc:
            previous, _ = load_run(folder)
            audit(previous, args.command, "failed", reason=str(exc))
            save_json(state, previous)
            raise
        receipt = {key: result[key] for key in ("id", "decision", "files", "verified_sources", "sha256") if key in result}
        audit(run, args.command, "completed", **receipt)
        save_json(state, run)
        return result


def argument_parser():
    parser = argparse.ArgumentParser(description="工程只读扫描、资料阅读、决策和证据报告")
    parser.add_argument("--version", action="version", version=__version__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("tools", help="探测当前解释器和 PATH 中的工具")
    descriptions = {
        "scan": "清点原工程名称和项目类型线索",
        "propose": "提交待用户确认的计划",
        "confirm": "落实用户的确认决定",
        "reject": "记录用户拒绝计划",
        "hold": "因资料冲突等关键事项暂停",
        "read": "阅读选定范围内的代码或工程资料",
        "report": "校验证据并发布已确认交付物",
        "status": "查看运行记录和决策",
    }
    commands = {}
    for name, description in descriptions.items():
        command = subcommands.add_parser(name, help=description)
        command.add_argument("--run", type=Path, required=True, help="与原工程目录独立的运行目录")
        commands[name] = command
    commands["scan"].add_argument("--root", type=Path, required=True)
    commands["propose"].add_argument("--plan", type=Path, required=True, help="UTF-8 JSON 计划")
    commands["confirm"].add_argument("--decision", required=True)
    commands["reject"].add_argument("--decision", required=True)
    commands["hold"].add_argument("--reason", required=True)
    commands["read"].add_argument("path", help="扫描结果中的项目相对路径")
    commands["read"].add_argument("--start", type=int, default=1)
    commands["read"].add_argument("--end", type=int)
    commands["read"].add_argument("--encoding")
    commands["report"].add_argument("--findings", type=Path, required=True)
    commands["status"].add_argument("--audit", action="store_true")
    return parser


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    args = argument_parser().parse_args()
    if args.command == "read" and args.end is None:
        args.end = args.start + 19
    try:
        result = perform(args)
    except (AnalysisError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
