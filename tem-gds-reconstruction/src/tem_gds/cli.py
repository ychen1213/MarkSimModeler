from __future__ import annotations

import argparse
from dataclasses import replace
import json
import sys
from pathlib import Path

from .project import Material, load_project, read_json


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="tem-gds", description="TEM 与 GDS 的三维周期单胞重建")
    commands = parser.add_subparsers(dest="command")
    gui = commands.add_parser("gui", help="打开桌面界面")
    gui.add_argument("project", nargs="?", type=Path)
    demo = commands.add_parser("demo", help="生成配套的合成 GDS 与 TEM 样例")
    demo.add_argument("folder", type=Path)
    prepare = commands.add_parser("prepare", help="从 TEM、掩膜和 GDS 配置准备工程")
    prepare.add_argument("inputs", type=Path, help="输入配置 JSON")
    prepare.add_argument("--out", required=True, type=Path, help="输出工程 JSON")
    build = commands.add_parser("build", help="重建并导出一个单胞")
    build.add_argument("project", type=Path)
    build.add_argument("--out", required=True, type=Path)
    build.add_argument("--format", action="append", choices=("npz", "vtp", "stl", "lsf"))
    build.add_argument("--variant", type=Path, help="单个工况的参数 JSON")
    build.add_argument("--surface", choices=("continuous", "voxel"), help="覆盖工程的三角面生成方式")
    build.add_argument("--surface-step", type=float, nargs=3, metavar=("DX", "DY", "DZ"),
                       help="连续表面的采样步长，单位 nm")
    sweep = commands.add_parser("sweep", help="批量生成几何扫描工况")
    sweep.add_argument("project", type=Path)
    sweep.add_argument("scan", type=Path)
    sweep.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)

    try:
        if args.command in (None, "gui"):
            from .gui import run
            return run(getattr(args, "project", None)) or 0

        if args.command == "demo":
            from .demo import make_demo
            print(make_demo(args.folder))
            return 0

        if args.command == "prepare":
            from .api import prepare_project

            base = args.inputs.resolve().parent
            inputs = read_json(args.inputs)
            for key in ("gds_path", "image_path", "mask", "seeds"):
                if isinstance(inputs.get(key), str):
                    inputs[key] = (base / inputs[key]).resolve()
            if inputs.get("materials") is not None:
                inputs["materials"] = tuple(Material(**entry) for entry in inputs["materials"])
            prepare_project(project_path=args.out, **inputs)
            print(args.out.resolve())
            return 0

        project = load_project(args.project)
        if args.command == "build":
            from .export import export
            from .workflow import FORMATS, build

            if args.surface or args.surface_step:
                project = replace(project, surface_mode=args.surface or project.surface_mode,
                                  surface_spacing_nm=tuple(args.surface_step) if args.surface_step else project.surface_spacing_nm)
            values = read_json(args.variant) if args.variant else None
            grid = build(project, values)
            files = export(grid, project, args.out, formats=args.format or FORMATS)
            diagnostic = read_json(args.out / files["metadata"]).get("lumerical_import_diagnostic")
            print(json.dumps({"files": files, "grid": grid.labels.shape,
                              "spacing_nm": grid.spacing_nm, "diagnostics": grid.metadata}, ensure_ascii=False, indent=2))
            if diagnostic:
                print(diagnostic, file=sys.stderr)
            return 2 if diagnostic else 0

        from .workflow import sweep

        def progress(index, total, row):
            print(f"[{index}/{total}] {row['case']} {row['status']} {row.get('error', '')}", flush=True)

        rows = sweep(project, read_json(args.scan), args.out, progress=progress)
        print(args.out / "manifest.csv")
        return int(any(row["status"] != "ok" for row in rows))
    except (ValueError, OSError, KeyError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
