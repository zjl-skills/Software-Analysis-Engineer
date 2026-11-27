"""独立检查 Skill 包、仓库引用、最低 Python 语法和可选解析环境。"""

import argparse
import ast
import importlib.util
import re
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "software-embedded-analysis"
PARSERS = ("pypdf", "docx", "openpyxl", "pptx")


def check(condition, message):
    if not condition:
        raise SystemExit(message)


def read(path):
    return path.read_text(encoding="utf-8")


def check_metadata():
    match = re.match(r"\A---\n(.+?)\n---\n", read(SKILL / "SKILL.md"), flags=re.DOTALL)
    check(match, "SKILL.md 须以 YAML 前置元数据开始")
    metadata = yaml.safe_load(match[1])
    check(isinstance(metadata, dict), "Skill 元数据须为映射")
    name, description = metadata.get("name"), metadata.get("description")
    check(name == SKILL.name and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) and len(name) <= 64,
          "Skill 名称须与目录匹配并遵守命名规则")
    check(isinstance(description, str) and 0 < len(description.strip()) <= 1024, "Skill description 长度无效")
    data = yaml.safe_load(read(SKILL / "agents/openai.yaml"))
    interface = data.get("interface", {}) if isinstance(data, dict) else {}
    check(isinstance(interface, dict), "agents/openai.yaml 的 interface 须为映射")
    display, short = interface.get("display_name"), interface.get("short_description")
    check(isinstance(display, str) and display.strip(), "界面名称缺失")
    check(isinstance(short, str) and 25 <= len(short) <= 64, "界面短描述须为 25–64 字符")
    for field in ("icon_small", "icon_large"):
        if field in interface:
            path = (SKILL / interface[field]).resolve()
            check(path.is_relative_to(SKILL) and path.is_file(), f"界面资源无效：{field}")


def check_links():
    docs = [ROOT / "README.md", *ROOT.joinpath("docs").rglob("*.md"), *SKILL.rglob("*.md")]
    for doc in docs:
        for target in re.findall(r"\]\(([^)\s]+)\)", read(doc)):
            if target.startswith("#") or re.match(r"^[a-z]+:", target):
                continue
            allowed = SKILL if doc.is_relative_to(SKILL) else ROOT
            path = (doc.parent / target.split("#", 1)[0]).resolve()
            check(path.is_relative_to(allowed) and path.exists(),
                  f"{doc.relative_to(ROOT)} 的链接目标不存在或超出发布范围：{target}")


def check_syntax():
    for path in (*SKILL.rglob("*.py"), *ROOT.joinpath("tests").rglob("*.py")):
        source = read(path)
        relative = str(path.relative_to(ROOT))
        ast.parse(source, filename=relative, feature_version=(3, 10))
        compile(source, relative, "exec")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--documents", choices=("minimal", "complete"))
    args = parser.parse_args()
    if args.documents:
        present = {module for module in PARSERS if importlib.util.find_spec(module) is not None}
        expected = set(PARSERS) if args.documents == "complete" else set()
        check(present == expected, f"{args.documents} 文档依赖环境不匹配：{sorted(present)}")
    check_metadata()
    check_links()
    check_syntax()
    print("Skill 元数据、引用和 Python 3.10 语法校验通过")


if __name__ == "__main__":
    main()
