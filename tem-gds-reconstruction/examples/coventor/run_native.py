"""Build the independent Coventor validation specimen in a new ASCII work directory."""

from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4
import xml.etree.ElementTree as ET

import gdstk


PERIOD_UM = (1.60, 0.80)
NOMINAL_UM = (
    (0.24, 0.104, 0.80, 0.416),
    (0.26, 0.520, 0.88, 0.728),
    (1.12, 0.120, 1.424, 0.384),
)
SPACING_NM = 8.0
NATIVE_STEM = "ValidationSpecimen"


def expr(element, value):
    element.set("___expression", str(value))
    element.attrib.pop("___lastKnownValue", None)


def material(container, name):
    for item in list(container):
        container.remove(item)
    family, member = name.strip("/").split("/")
    ET.SubElement(container, f"_MaterialNodeType_{family}_MaterialLeafType_{member}",
                  {"UserDefinedName": name, "isEnable": "true"})


def clone_step(document, kind, display_name, template_name):
    source = next(item for item in document.iter("___Item")
                  if item.get("___Type") == kind and item.get("___Name") == template_name)
    step = deepcopy(source)
    step.set("UUID", str(uuid4()))
    step.set("___Name", display_name)
    step.attrib.pop("stepDisabled", None)
    props = step.find("___Properties")
    props.find("stepName").set("___text", display_name)
    return step, props


def launch(command, directory, env, logfile):
    with logfile.open("wb") as log:
        completed = subprocess.run([str(arg) for arg in command], cwd=directory, env=env,
                                   stdout=log, stderr=subprocess.STDOUT, check=False,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if completed.returncode != 0:
        raise RuntimeError(f"Exit {completed.returncode} from {command[0]}. See {logfile}.")


def draw_layout(path, bias_xy_um, native):
    layout = gdstk.Library(unit=1e-6, precision=1e-9)
    unit = layout.new_cell("PERIOD")
    bx, by = bias_xy_um
    for x0, y0, x1, y1 in NOMINAL_UM:
        unit.add(gdstk.rectangle((x0 + bx, y0 + by), (x1 - bx, y1 - by), layer=1))
    top = layout.new_cell("VALIDATION_MARK")
    for i in (-1, 0, 1):
        for j in (-1, 0, 1):
            top.add(gdstk.Reference(unit, origin=(i * PERIOD_UM[0], j * PERIOD_UM[1])))
    if native:
        px, py = PERIOD_UM
        top.add(gdstk.rectangle((-px, -py), (2 * px, 2 * py), layer=99))
    layout.write_gds(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, required=True, help="New ASCII path for SEMulator3D")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--install", type=Path, default=Path("D:/SEMulator3D9"))
    parser.add_argument("--tutorial-code", type=Path,
                        default=Path("D:/CoventorProjects/AH53_Process_Tutorial/code"))
    args = parser.parse_args()
    stage = args.stage.resolve()
    str(stage).encode("ascii")
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("Use a new output directory to preserve the frozen validation specimen.")
    stage.mkdir(parents=True)
    blind = output / "blind_input"
    truth = output / "truth"
    blind.mkdir(parents=True, exist_ok=True)
    truth.mkdir(parents=True, exist_ok=True)

    # Reuse the existing native launch environment and basic wafer step templates.
    sys.dont_write_bytecode = True
    tutorial_code = args.tutorial_code.resolve()
    sys.path.insert(0, str(tutorial_code))
    from run_process import discover, native_env

    install, python, builder = discover(args.install.resolve())
    env = native_env(install, python, stage)
    launch([python, tutorial_code / "project_generator.py", "--output", stage,
            "--semulator-root", install, "--mode", "nonideal", "--voxel-nm", str(SPACING_NM),
            "--planes"], stage, env, stage / "generate_inputs.log")

    previous = "AH53_Nonideal"
    process = ET.parse(stage / f"{previous}.vproc")
    assembly = ET.parse(stage / f"{previous}.zam")
    draw_layout(stage / f"{NATIVE_STEM}.gds", (0.028, 0.016), native=True)
    shutil.copy2(stage / f"{previous}.vmpd", stage / f"{NATIVE_STEM}.vmpd")
    (stage / f"{NATIVE_STEM}-layermap.txt").write_text("AH53_KEEP  1  0\nDOMAIN  99  0\n", encoding="ascii")

    props = process.find("___Properties/materialDatabase")
    materials_file = (stage / f"{NATIVE_STEM}.vmpd").as_posix()
    props.set("RelativeFileName", materials_file)
    props.set("___text", materials_file)
    flow = process.find("___DocumentTree")
    wafer, resist, expose, etch, _, _, strip, export = flow.findall("___Item")
    expr(wafer.find("___Properties/thickness"), 0.320)
    expr(resist.find("___Properties/thickness"), 0.120)
    # Use deterministic mask rounding and a native directional taper etch.
    litho = expose.find("___Properties/lithography")
    litho.find("edgeNoise").set("isEnable", "false")
    expr(litho.find("lithographyEmulation/sizeThreshold"), 0.032)
    ep = etch.find("___Properties")
    expr(ep.find("depth"), 0.208)
    ep.find("patternDependenceWrapper").set("isEnable", "false")
    silicon = next(item for item in ep.find("materials") if item.get("UserDefinedName") == "/Silicon/Si_Xtal")
    expr(silicon.find("etchType/taper/sidewallAngle"), 12)

    for item in flow.findall("___Item"):
        flow.remove(item)
    flow.extend((wafer, resist, expose, etch, strip))
    deposit_ref = ET.parse(install / "Examples/Semiconductor/14nmFinFET/14nmFinFET.vproc")
    for name, role, thickness, kind in (
        ("SiN conformal liner", "/Nitrides/Si3N4_LPCVD", 0.024, "conformal"),
        ("Oxide planarizing fill", "/Oxides/SiO2_TEOS", 0.056, "planarizing"),
        ("Hf oxide cap", "/Oxides/HfOx", 0.040, "straight"),
    ):
        step, values = clone_step(deposit_ref, "Deposit", name, "DEP MandRes")
        for template_mask in values.findall(".//mask/name"):
            template_mask.set("___text", "")
        expr(values.find("thickness"), thickness)
        material(values.find("material"), role)
        values.find("type").set("___activeMember", kind + " ")
        values.find("stepAction").set("___text", kind.title() + " Deposit")
        values.find("stepAction").set("icon", ":/icons/Deposit_" + kind)
        flow.append(step)

    result = stage / f"{NATIVE_STEM}.vdata"
    export.find("___Properties/outputFileName").set("___text", result.as_posix())
    flow.append(export)
    (stage / f"{NATIVE_STEM}.vproc").write_bytes(ET.tostring(process.getroot(), encoding="utf-8", xml_declaration=True))

    dp = assembly.find("DocumentProperties")
    dp.find("LayoutFile").set("Filename", (stage / f"{NATIVE_STEM}.gds").as_posix())
    dp.find("LayoutFile").set("TopCell", "VALIDATION_MARK")
    dp.find("ProcessFile").set("Filename", (stage / f"{NATIVE_STEM}.vproc").as_posix())
    dp.find("Output").set("Directory", (stage / f"{NATIVE_STEM}-Output").as_posix() + "/")
    dp.find("ManagerProperties").set("LayerMapFileName", (stage / f"{NATIVE_STEM}-layermap.txt").as_posix())
    dp.find("UserProperties").set("Comments", "Blind reconstruction validation specimen. Geometric test, not a calibrated process.")
    dp.find("UserProperties").set("LastModified", datetime.now().strftime("%A %B %d, %Y"))
    project = stage / f"{NATIVE_STEM}.zam"
    assembly.write(project, encoding="utf-8", xml_declaration=True)

    print(f"Native build started. Log: {stage / 'native-build.log'}", flush=True)
    launch([builder, "-m", project, "--killFile", stage / "cancel-native.request"],
           stage, env, stage / "native-build.log")
    state = ET.parse(project).find("DocumentProperties/ModelProperties")
    if state.get("IsComplete", "").lower() != "true" or not result.is_file():
        raise RuntimeError("ModelBuilder did not produce a complete specimen and VDATA.")
    for artifact in (*stage.glob(f"{NATIVE_STEM}.*"), stage / "native-build.log",
                     stage / f"{NATIVE_STEM}-layermap.txt"):
        shutil.copy2(artifact, truth / artifact.name)
    draw_layout(blind / "nominal.gds", (0.0, 0.0), native=False)
    (truth / "native_run.json").write_text(json.dumps({
        "semulator": "Coventor SEMulator3D 9.3 ModelBuilder",
        "native_build_complete": True,
        "native_build_command": [str(builder), "-m", str(project)],
        "stage": str(stage),
        "spacing_nm": SPACING_NM,
        "period_nm": [1000 * period for period in PERIOD_UM],
        "native_layout_layer": [1, 0], "native_domain_layer": [99, 0],
        "input_bias_per_side_nm": [28, 16],
        "native_etch_depth_nm": 208, "native_taper_deg": 12,
    }, indent=2) + "\n", encoding="utf-8")
    print(f"Native build complete. VDATA: {truth / result.name}", flush=True)


if __name__ == "__main__":
    main()
