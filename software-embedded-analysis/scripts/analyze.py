"""软件与嵌入式软件分析 Skill 的命令行入口。"""

import argparse
import json
import sys
from pathlib import Path, PurePosixPath

from analysis_engine import __version__
from analysis_engine.documents import IMAGES, MAX_POSITION, OCR_TEXT, read_window, tool_inventory
from analysis_engine.filesystem import AnalysisError, is_link, open_directory, resolve_path, signature
from analysis_engine.project import DEFAULT_ENTRIES, MAX_DOCUMENT_BYTES, in_scope, inventory, read_source
from analysis_engine.reporting import publish_reports, render_reports, validate_reports
from analysis_engine.session import (
    MAX_OBSERVATION_CHARS, active_decision, assert_disjoint, audit, begin_operation, decide, delivery_catalog,
    hold, load_run, observation_cost, propose, read_json, run_lock, save_run,
)


def scan(root_path, folder, limit):
    root = resolve_path(root_path)
    if not root.is_dir():
        raise AnalysisError("工程根路径须为目录")
    assert_disjoint(root, folder)
    if folder.exists():
        raise AnalysisError("扫描需要一个新的运行目录")
    with open_directory(root, allow_traverse_only=True) as source:
        discovered = inventory(source, limit)
        run = {
            "schema_version": "1.0", "root": str(root), "inventory": discovered,
            "source_identity": list(source.identity),
            "gate": {"status": "unconfirmed", "decisions": [], "hold_reason": None},
            "observations": {}, "observation_chars": 0, "publications": {}, "audit": [],
        }
        audit(run, "scan", "completed", root=str(root), files=len(discovered["files"]),
              directories=len(discovered["directories"]), warnings=len(discovered["warnings"]))
        with open_directory(folder, create=True, forbidden=source.identity) as run_folder, run_lock(run_folder):
            source.verify_binding()
            save_run(run_folder, run)
    return {"run": str(folder), "inventory": discovered, "deliverables": delivery_catalog()}


def require_source(path, run, decision):
    if not in_scope(path, decision["plan"]["scope"]):
        raise AnalysisError(f"目标不在已确认的分析范围：{path}")
    if path not in run["inventory"]["files"]:
        raise AnalysisError(f"目标不在项目文件清单：{path}")


def read_observation(args, run, root, decision):
    require_source(args.path, run, decision)
    if (args.ocr_source is None) != (args.ocr_page is None):
        raise AnalysisError("--ocr-source 和 --ocr-page 须同时提供")
    origin = None
    if args.ocr_source is not None:
        require_source(args.ocr_source, run, decision)
        if PurePosixPath(args.path).suffix.casefold() not in OCR_TEXT:
            raise AnalysisError("OCR 派生文件须为 TXT、Markdown 或 CSV")
        if PurePosixPath(args.ocr_source).suffix.casefold() not in IMAGES | {".pdf"}:
            raise AnalysisError("OCR 原件须为 PDF 或受支持的图片格式")
        if not 1 <= args.ocr_page <= MAX_POSITION:
            raise AnalysisError(f"OCR 原件页号须在 1..{MAX_POSITION}")
        _, digest = read_source(root, args.ocr_source, MAX_DOCUMENT_BYTES)
        origin = {"path": args.ocr_source, "page": args.ocr_page, "sha256": digest}
    result = read_window(root, args.path, args.start, args.end, args.encoding)
    if origin:
        result["origin"] = origin
        result["notes"].append("OCR 页号由调用方映射，请人工核对派生文本与原页。")
    count = observation_cost(result["segments"])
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
        path for item in reports.values() for finding in item["findings"] for evidence in finding["evidence"]
        for path in (evidence["path"], evidence.get("origin", {}).get("path")) if path is not None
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
    with open_directory(root, allow_traverse_only=True) as source:
        actual_identity = list(source.identity)
        if run.get("source_identity", actual_identity) != actual_identity:
            raise AnalysisError("原工程根目录已被替换，请为当前工程开启新的运行")
        if command == "read":
            result = read_observation(args, run, source, decision)
        else:
            result = report(args, folder, run, source, decision)
        run["source_identity"] = actual_identity
        return result


def change_run(args, folder, run, root, token):
    with run_lock(folder):
        if signature(folder.stat("run.json")) != token:
            run, root, token = load_run(folder)
        detail = {key: str(value) if isinstance(value, Path) else value
                  for key, value in vars(args).items() if key not in {"run", "command"}}
        attempt = begin_operation(run, args.command, detail)
        token = save_run(folder, run, token)
        try:
            result = dispatch(args, folder, run, root)
        except (AnalysisError, OSError) as exc:
            try:
                previous, _, current_token = load_run(folder)
                if current_token != token:
                    raise AnalysisError("运行记录已被其他写入者修改")
                audit(previous, args.command, "failed", attempt=attempt, reason=str(exc))
                save_run(folder, previous, token)
            except (AnalysisError, OSError) as audit_error:
                raise AnalysisError(f"{exc}。失败事件无法保存：{audit_error}") from exc
            raise
        receipt = {key: result[key] for key in ("id", "decision", "files", "verified_sources", "sha256") if key in result}
        audit(run, args.command, "completed", attempt=attempt, **receipt)
        save_run(folder, run, token)
        return result


def perform(args):
    if args.command == "tools":
        return tool_inventory()
    # 解析父目录的显式别名，随后由安全打开检查运行目录本身。
    parent = resolve_path(args.run.parent, strict=False)
    folder = parent.parent if args.run.name == ".." else parent / args.run.name
    try:
        if is_link(folder.lstat()):
            raise AnalysisError("运行目录必须使用实际路径")
    except FileNotFoundError:
        pass
    if args.command == "scan":
        return scan(args.root, folder, args.max_entries)
    with open_directory(folder, allow_traverse_only=args.command == "status") as directory:
        run, root, token = load_run(directory)
        if args.command != "status":
            return change_run(args, directory, run, root, token)
        if args.audit:
            return run["audit"]
        return {
            "schema_version": run["schema_version"], "root": run["root"], "gate": run["gate"],
            "observation_count": len(run["observations"]), "publications": run["publications"],
        }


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
    commands["scan"].add_argument("--max-entries", type=int, default=DEFAULT_ENTRIES, help="扫描项上限")
    commands["propose"].add_argument("--plan", type=Path, required=True, help="UTF-8 JSON 计划")
    commands["confirm"].add_argument("--decision", required=True)
    commands["reject"].add_argument("--decision", required=True)
    commands["hold"].add_argument("--reason", required=True)
    commands["read"].add_argument("path", help="扫描结果中的项目相对路径")
    commands["read"].add_argument("--start", type=int, default=1)
    commands["read"].add_argument("--end", type=int)
    commands["read"].add_argument("--encoding")
    commands["read"].add_argument("--ocr-source", help="OCR 原件在工程中的相对路径")
    commands["read"].add_argument("--ocr-page", type=int, help="OCR 文本对应的原件物理页，从 1 开始")
    commands["report"].add_argument("--findings", type=Path, required=True)
    commands["status"].add_argument("--audit", action="store_true")
    return parser


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    args = argument_parser().parse_args()
    if args.command == "read" and args.end is None:
        args.end = args.start + 19
    try:
        result = perform(args)
    except (AnalysisError, OSError, UnicodeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
