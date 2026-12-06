#!/usr/bin/env python3
"""garden - a tiny plaintext garden system.

Data lives in ./data next to this script (override with GARDEN_DATA):
  data/plants/<slug>.toml   one file per variety (edit by hand, too!)
  data/sowings.csv          what was sown, when, where
  data/journal.csv          free-form garden diary
  data/batches.csv          cider, jam, juice ... production log

Stdlib only (Python 3.11+). Run `garden -h` or `garden <command> -h`.
Interfaces are documented in CONTRACT.md - keep it in sync (`garden contract`).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import re
import sys
import tomllib
from pathlib import Path
import shutil
import subprocess
import hashlib

_RECT_UNSKEW_SWIFT = r"""
import Foundation
import Vision
import CoreImage
import AppKit

guard CommandLine.arguments.count >= 3 else {
    fputs("usage: rect-unskew <input> <output>\n", stderr)
    exit(2)
}

let inURL = URL(fileURLWithPath: CommandLine.arguments[1])
let outURL = URL(fileURLWithPath: CommandLine.arguments[2])

guard let ciImage = CIImage(contentsOf: inURL) else {
    fputs("failed to load image\n", stderr)
    exit(1)
}

let request = VNDetectRectanglesRequest()
request.maximumObservations = 5
request.minimumAspectRatio = 0.25
request.minimumConfidence = 0.4
request.quadratureTolerance = 30.0

let handler = VNImageRequestHandler(ciImage: ciImage, options: [:])
do {
    try handler.perform([request])
} catch {
    fputs("vision error: \(error)\n", stderr)
    exit(1)
}

guard let rect = request.results?.first else {
    fputs("no rectangle found\n", stderr)
    exit(3)
}

let extent = ciImage.extent
func toPixels(_ p: CGPoint) -> CGPoint {
    CGPoint(x: p.x * extent.width, y: p.y * extent.height)
}

let filter = CIFilter(name: "CIPerspectiveCorrection")!
filter.setValue(ciImage, forKey: kCIInputImageKey)
filter.setValue(CIVector(cgPoint: toPixels(rect.topLeft)), forKey: "inputTopLeft")
filter.setValue(CIVector(cgPoint: toPixels(rect.topRight)), forKey: "inputTopRight")
filter.setValue(CIVector(cgPoint: toPixels(rect.bottomRight)), forKey: "inputBottomRight")
filter.setValue(CIVector(cgPoint: toPixels(rect.bottomLeft)), forKey: "inputBottomLeft")

guard let outputImage = filter.outputImage else {
    fputs("perspective correction failed\n", stderr)
    exit(1)
}

let ctx = CIContext(options: nil)
let ext = outURL.pathExtension.lowercased()
let colorSpace = CGColorSpaceCreateDeviceRGB()

do {
    if ext == "png" {
        try ctx.writePNGRepresentation(of: outputImage, to: outURL, format: .RGBA8, colorSpace: colorSpace)
    } else {
        try ctx.writeJPEGRepresentation(of: outputImage, to: outURL, colorSpace: colorSpace, options: [:])
    }
} catch {
    fputs("failed writing output: \(error)\n", stderr)
    exit(1)
}
"""



DATA = Path(os.environ.get("GARDEN_DATA", Path(__file__).resolve().parent / "data"))
PLANTS = DATA / "plants"
CSV_SCHEMAS = {
    "sowings": ["date", "plant", "qty", "where", "note"],
    "journal": ["date", "plant", "tags", "text"],
    "batches": ["id", "date", "kind", "product", "quantity", "unit",
                "ingredients", "rating", "note"],
}

PLANT_KEYS = [
    "name",
    "latin",
    "kind",
    "supplier",
    "source",
    "colors",
    "cut_flower",
    "sow_indoor",
    "sow_outdoor",
    "harvest",
    "sun",
    "height_cm",
    "notes",
    "growing",
    "image",
    "ocr_text",
]

MONTHS = "jan feb mar apr maj jun jul aug sep okt nov dec".split()

MEDIA_DIR_NAME = "media/plants"

LAYOUT_PROFILES: dict[str, dict] = {
    "generic": {
        "supplier": None,
        "month_hints": {
            "sow_indoor": ["förod", "indoor", "förkultur", "inne"],
            "sow_outdoor": ["direktså", "outdoor", "friland", "ute"],
            "harvest": ["blom", "skörd", "harvest", "bloom"],
        },
    },
    "impecta": {
        "supplier": "Impecta",
        "month_hints": {
            "sow_indoor": ["förodling", "förodla", "inne"],
            "sow_outdoor": ["direktsådd", "direktså", "friland"],
            "harvest": ["blomning", "skörd"],
        },
    },
}

_NON_LATIN_PHRASES = {
    "sista förs",
    "batch ez",
    "impecta fröhandel",
    "växtläge",
    "såtid",
    "skördetid",
    "månad",
    "direktsådd",
    "förodling",
    "blomning",
    "mer information",
    "lågsta garanterad",
}

_HERB_HINTS = (
    "persilja",
    "basilika",
    "dill",
    "gräslök",
    "koriander",
    "timjan",
    "oregano",
    "rosmarin",
    "salvia",
    "mynta",
    "örtkrydda",
)

_VEG_HINTS = (
    "morot",
    "rädisa",
    "tomat",
    "gurka",
    "sallat",
    "ärtor",
    "bönor",
    "kål",
    "lök",
    "pumpa",
    "squash",
    "rödbeta",
)

_BOILERPLATE_SUBSTRINGS = (
    "impecta fröhandel",
    "den naturliga frökällan",
    "impecta.se",
    "mer information",
    "lågsta garanterad grobarhet",
    "eu:s regler",
    "månad",
    "såtid",
    "skördetid",
    "växtläge",
)

CROP_HINTS: dict[str, tuple[float, float, float, float]] = {
    # (center_x, center_y, max_width, max_height) in normalized 0..1 image space
    "narrow": (0.50, 0.49, 0.78, 0.42),
    "medium": (0.50, 0.49, 0.88, 0.52),
    "wide": (0.50, 0.50, 0.98, 0.85),
}





# ---------- helpers ----------------------------------------------------------
def slugify(text: str) -> str:
    text = text.lower().translate(str.maketrans("åäöéü", "aaoeu"))
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def months(spec: str | None) -> list[int]:
    """'3-5,9' -> [3, 4, 5, 9]"""
    out: list[int] = []
    for part in filter(None, (spec or "").replace(" ", "").split(",")):
        a, _, b = part.partition("-")
        out.extend(range(int(a), int(b or a) + 1))
    return sorted(set(m for m in out if 1 <= m <= 12))


def fmt_months(ms: list[int]) -> str:
    return ",".join(MONTHS[m - 1] for m in ms) or "-"


def iso_date(s: str) -> str:
    """argparse type: 'today' or YYYY-MM-DD -> ISO date string."""
    if s == "today":
        return dt.date.today().isoformat()
    try:
        return dt.date.fromisoformat(s).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {s!r}")


def toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{s}"'


def write_toml(path: Path, data: dict) -> None:
    keys = [k for k in PLANT_KEYS if k in data] + [k for k in data if k not in PLANT_KEYS]
    lines = [f"{k} = {toml_value(data[k])}" for k in keys if data[k] not in (None, "", [])]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_plants() -> dict[str, dict]:
    PLANTS.mkdir(parents=True, exist_ok=True)
    return {p.stem: tomllib.loads(p.read_text(encoding="utf-8"))
            for p in sorted(PLANTS.glob("*.toml"))}


def csv_path(name: str) -> Path:
    path = DATA / f"{name}.csv"
    if not path.exists():
        DATA.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(CSV_SCHEMAS[name])
    return path


def append_row(name: str, row: dict) -> None:
    with csv_path(name).open("a", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=CSV_SCHEMAS[name]).writerow(row)


def read_rows(name: str) -> list[dict]:
    with csv_path(name).open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def table(rows: list[dict], cols: list[str]) -> None:
    if not rows:
        print("(nothing yet)")
        return
    w = {c: max(len(c), *(len(str(r.get(c, ""))) for r in rows)) for c in cols}
    print("  ".join(c.upper().ljust(w[c]) for c in cols))
    for r in rows:
        print("  ".join(str(r.get(c, "")).ljust(w[c]) for c in cols))


def need_plant(slug: str | None) -> None:
    if slug and not (PLANTS / f"{slug}.toml").exists():
        sys.exit(f"unknown plant '{slug}' - see `garden plant list`")


# ---------- commands ---------------------------------------------------------
def cmd_plant_add(a):
    slug = a.slug or slugify(a.name)
    path = PLANTS / f"{slug}.toml"
    if path.exists():
        sys.exit(f"{path} already exists - edit it with: $EDITOR {path}")
    PLANTS.mkdir(parents=True, exist_ok=True)
    write_toml(path, {
        "name": a.name, "latin": a.latin, "kind": a.kind, "supplier": a.supplier,
        "source": a.source, "colors": a.color or [], "cut_flower": a.cut,
        "sow_indoor": months(a.indoor), "sow_outdoor": months(a.outdoor),
        "harvest": months(a.harvest), "sun": a.sun, "height_cm": a.height,
        "quantity": a.qty, "notes": a.notes,
    })
    print(f"created {path.relative_to(DATA.parent)}")


def cmd_plant_list(a):
    rows = []
    for slug, p in load_plants().items():
        if a.kind and p.get("kind") != a.kind:
            continue
        if a.color and a.color not in p.get("colors", []):
            continue
        if a.cut and not p.get("cut_flower"):
            continue
        rows.append({"slug": slug, "name": p.get("name", ""), "kind": p.get("kind", ""),
                     "colors": ",".join(p.get("colors", [])),
                     "indoor": fmt_months(p.get("sow_indoor", [])),
                     "outdoor": fmt_months(p.get("sow_outdoor", []))})
    table(rows, ["slug", "name", "kind", "colors", "indoor", "outdoor"])


def cmd_plant_show(a):
    need_plant(a.slug)
    print((PLANTS / f"{a.slug}.toml").read_text(encoding="utf-8"), end="")
    sown = [r for r in read_rows("sowings") if r["plant"] == a.slug]
    notes = [r for r in read_rows("journal") if r["plant"] == a.slug]
    if sown:
        print("\n# sowings")
        table(sown, ["date", "qty", "where", "note"])
    if notes:
        print("\n# journal")
        table(notes, ["date", "tags", "text"])


def cmd_calendar(a):
    m = a.month or dt.date.today().month
    print(f"== {MONTHS[m - 1]} ==")
    for label, key in [("sow indoors", "sow_indoor"), ("sow outdoors", "sow_outdoor"),
                       ("harvest / bloom", "harvest")]:
        names = [p["name"] for p in load_plants().values() if m in p.get(key, [])]
        print(f"{label:16} {', '.join(names) or '-'}")


def cmd_sow(a):
    need_plant(a.plant)
    append_row("sowings", {"date": a.date, "plant": a.plant, "qty": a.qty,
                           "where": a.where, "note": a.note})
    print(f"sowed {a.plant} ({a.date})")


def cmd_log(a):
    need_plant(a.plant)
    append_row("journal", {"date": a.date, "plant": a.plant or "",
                           "tags": ",".join(a.tag or []), "text": " ".join(a.text)})
    print("noted.")


def cmd_journal(a):
    rows = read_rows("journal")
    if a.tag:
        rows = [r for r in rows if a.tag in r["tags"].split(",")]
    table(rows[-a.n:], ["date", "plant", "tags", "text"])


def cmd_batch_add(a):
    rows = read_rows("batches")
    year = a.date[:4]
    n = 1 + sum(r["id"].startswith(f"{a.kind}-{year}") for r in rows)
    bid = f"{a.kind}-{year}-{n:02d}"
    append_row("batches", {"id": bid, "date": a.date, "kind": a.kind,
                           "product": a.product, "quantity": a.quantity, "unit": a.unit,
                           "ingredients": a.ingredients, "rating": a.rating or "",
                           "note": a.note})
    print(f"batch {bid} recorded")


def cmd_batch_list(a):
    rows = read_rows("batches")
    if a.kind:
        rows = [r for r in rows if r["kind"] == a.kind]
    table(rows, ["id", "date", "product", "quantity", "unit", "rating", "note"])


def cmd_validate(a):
    errors = []
    plants = {}
    for p in sorted(PLANTS.glob("*.toml")):
        try:
            plants[p.stem] = d = tomllib.loads(p.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            errors.append(f"{p.name}: invalid TOML: {e}")
            continue
        if "name" not in d:
            errors.append(f"{p.name}: missing 'name'")
        for k in ("sow_indoor", "sow_outdoor", "harvest"):
            if any(not isinstance(m, int) or not 1 <= m <= 12 for m in d.get(k, [])):
                errors.append(f"{p.name}: {k} must be months 1-12")
    for name, cols in CSV_SCHEMAS.items():
        rows = read_rows(name)
        with csv_path(name).open(encoding="utf-8") as f:
            if f.readline().strip().split(",") != cols:
                errors.append(f"{name}.csv: header should be {','.join(cols)}")
        for i, r in enumerate(rows, start=2):
            try:
                dt.date.fromisoformat(r["date"])
            except (ValueError, TypeError):
                errors.append(f"{name}.csv:{i}: bad date {r['date']!r}")
            if r.get("plant") and r["plant"] not in plants:
                errors.append(f"{name}.csv:{i}: unknown plant {r['plant']!r}")
    print("\n".join(errors) or f"ok - {len(plants)} plants, all files valid")
    sys.exit(1 if errors else 0)


# ---------- contract (generated section of CONTRACT.md) ---------------------
BEGIN = "<!-- BEGIN GENERATED: garden contract -->"
END = "<!-- END GENERATED -->"


def _usage(parser: argparse.ArgumentParser) -> str:
    parts = []
    for act in parser._actions:
        if isinstance(act, argparse._HelpAction):
            continue
        if not act.option_strings:  # positional
            s = act.metavar or act.dest.upper() + ("..." if act.nargs == "+" else "")
            parts.append(f"[{s}]" if act.nargs == "?" else s)
            continue
        flag = max(act.option_strings, key=len)
        if act.nargs == 0:  # store_true
            parts.append(f"[{flag}]")
            continue
        s = f"{flag} {act.metavar or act.dest.upper()}"
        if act.default not in (None, "", False):
            s += f"={act.default}"
        if isinstance(act, argparse._AppendAction):
            s += " ..."
        parts.append(s if act.required else f"[{s}]")
    return " ".join(parts)


def _walk(parser, prefix, help_=""):
    for act in parser._actions:
        if isinstance(act, argparse._SubParsersAction):
            helps = {c.dest: c.help for c in act._choices_actions}
            for name, sp in act.choices.items():
                yield from _walk(sp, f"{prefix} {name}", helps.get(name, ""))
            return
    yield f"{prefix} {_usage(parser)}".rstrip() + (f"  # {help_}" if help_ else "")


def contract_block() -> str:
    lines = [BEGIN, "### CLI (generated from argparse)", "```"]
    lines += list(_walk(build_parser(), "garden"))
    lines += ["```", "", "### Plant TOML keys (write order)",
              "`" + "`, `".join(PLANT_KEYS) + "`", "",
              "### CSV headers (exact, first line of each file)", "```"]
    lines += [f"data/{n}.csv: {','.join(c)}" for n, c in CSV_SCHEMAS.items()]
    lines += ["```", END]
    return "\n".join(lines)


def cmd_contract(a):
    block = contract_block()
    if not a.file:
        print(block)
        return
    path = Path(a.file)
    text = path.read_text(encoding="utf-8")
    pat = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END), re.S)
    if not pat.search(text):
        sys.exit(f"{path}: generated-section markers not found")
    new = pat.sub(lambda _: block, text)
    if a.write:
        path.write_text(new, encoding="utf-8")
        print(f"updated {path}")
    elif new != text:
        sys.exit(f"{path} is out of date - run: garden contract {path} --write")
    else:
        print(f"{path} matches the code")


# ---------- argument parsing -------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="garden", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True, metavar="command")

    plant = sub.add_parser("plant", help="seed / variety catalogue")
    psub = plant.add_subparsers(required=True, metavar="action")
    p = psub.add_parser("add", help="add a variety")
    p.add_argument("name")
    p.add_argument("--slug", help="file name (default: from name)")
    p.add_argument("--latin", default="")
    p.add_argument("--qty", default="1")
    p.add_argument("--kind", default="flower", help="flower|vegetable|herb|fruit|...")
    p.add_argument("--supplier", default="Impecta")
    p.add_argument("--source", default="", help='e.g. "advent calendar 2026, day 5"')
    p.add_argument("--color", action="append", help="repeatable")
    p.add_argument("--cut", action="store_true", help="good cut flower")
    p.add_argument("--indoor", help="months to sow indoors, e.g. 3-4")
    p.add_argument("--outdoor", help="months to sow outdoors, e.g. 5,6")
    p.add_argument("--harvest", help="months of harvest/bloom, e.g. 7-9")
    p.add_argument("--sun", default="", help="full|partial|shade")
    p.add_argument("--height", type=int, help="cm")
    p.add_argument("--notes", default="")
    p.set_defaults(func=cmd_plant_add)
    p = psub.add_parser("list", help="list varieties")
    p.add_argument("--kind")
    p.add_argument("--color")
    p.add_argument("--cut", action="store_true")
    p.set_defaults(func=cmd_plant_list)
    p = psub.add_parser("show", help="show one variety with history")
    p.add_argument("slug")
    p.set_defaults(func=cmd_plant_show)

    p = sub.add_parser("calendar", help="what to sow/harvest this month")
    p.add_argument("--month", type=int)
    p.set_defaults(func=cmd_calendar)

    p = sub.add_parser("sow", help="record a sowing")
    p.add_argument("plant")
    p.add_argument("--qty", default="")
    p.add_argument("--where", default="", help="e.g. windowsill, bed-3")
    p.add_argument("--date", default="today", type=iso_date)
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_sow)

    p = sub.add_parser("log", help="write a journal entry")
    p.add_argument("text", nargs="+")
    p.add_argument("--plant")
    p.add_argument("--tag", action="append")
    p.add_argument("--date", default="today", type=iso_date)
    p.set_defaults(func=cmd_log)

    p = sub.add_parser("journal", help="read the journal")
    p.add_argument("--tag")
    p.add_argument("-n", type=int, default=20)
    p.set_defaults(func=cmd_journal)

    batch = sub.add_parser("batch", help="cider, jam, juice ... batches")
    bsub = batch.add_subparsers(required=True, metavar="action")
    p = bsub.add_parser("add", help="record a batch")
    p.add_argument("kind", help="cider|jam|juice|...")
    p.add_argument("product", help='e.g. "Aroma + Ingrid Marie"')
    p.add_argument("--quantity", required=True)
    p.add_argument("--unit", default="l")
    p.add_argument("--ingredients", default="")
    p.add_argument("--rating", type=int)
    p.add_argument("--note", default="")
    p.add_argument("--date", default="today", type=iso_date)
    p.set_defaults(func=cmd_batch_add)
    p = bsub.add_parser("list", help="list batches")
    p.add_argument("--kind")
    p.set_defaults(func=cmd_batch_list)

    p = sub.add_parser("validate", help="check all data files (used by CI)")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("contract", help="print/check the generated contract block")
    p.add_argument("file", nargs="?")
    p.add_argument("--write", action="store_true")
    p.set_defaults(func=cmd_contract)

    p_pouch = sub.add_parser("pouch", help="ingest seed pouches via OCR and archive pictures")
    p_pouch_sub = p_pouch.add_subparsers(dest="pouch_cmd", required=True)
    p_pouch_ing = p_pouch_sub.add_parser("ingest", help="ingest front/back pouch images")
    p_pouch_ing.add_argument("images", nargs="+", help="sequence of pouch image paths")
    p_pouch_ing.add_argument("--pair-size", type=int, default=2, help="images per pouch (default 2: front+back)")
    p_pouch_ing.add_argument("--layout", choices=sorted(LAYOUT_PROFILES), default="generic", help="pouch layout profile")
    p_pouch_ing.add_argument("--name", help="override detected plant name")
    p_pouch_ing.add_argument("--slug", help="override plant slug")
    p_pouch_ing.add_argument("--supplier", help="override supplier")
    p_pouch_ing.add_argument("--source", help="source note (e.g. 'pouch batch 2026-12')")
    p_pouch_ing.add_argument("--image", help="specific image path to archive instead of first in group")
    p_pouch_ing.add_argument("--crop", help="crop box X,Y,W,H (pixels or 0..1 ratios)")
    p_pouch_ing.add_argument("--no-image", action="store_true", help="skip archiving picture")
    p_pouch_ing.add_argument("--overwrite", action="store_true", help="overwrite existing fields on existing plant")
    p_pouch_ing.add_argument("--dry-run", action="store_true", help="parse and preview without writing files")
    p_pouch_ing.add_argument("--quiet", action="store_true", help="suppress progress output on stderr")
    p_pouch_ing.add_argument(
        "--auto-crop",
        action="store_true",
        help="auto-detect and perspective-unskew a rectangular picture region (falls back to full image)",
        )
    p_pouch_ing.add_argument(
        "--crop-hint",
        choices=sorted(CROP_HINTS),
        default="narrow",
        help="framing hint when using --auto-crop (default: narrow)",
    )
    p_pouch_ing.set_defaults(func=cmd_pouch_ingest)

    p_crop = sub.add_parser("crop", help="crop and archive a picture for a plant")
    p_crop.add_argument("slug", help="existing plant slug")
    p_crop.add_argument("image", help="source image path")
    p_crop.add_argument("--crop", help="crop box X,Y,W,H (pixels or 0..1 ratios)")
    p_crop.add_argument("--dry-run", action="store_true", help="preview without writing files")
    p_crop.add_argument(
        "--auto-crop",
        action="store_true",
        help="auto-detect and perspective-unskew a rectangular picture region (falls back to full image)",
    )
    p_crop.add_argument(
        "--crop-hint",
        choices=sorted(CROP_HINTS),
        default="narrow",
        help="framing hint when using --auto-crop (default: narrow)",
    )
    p_crop.set_defaults(func=cmd_plant_crop)

    return ap


def run_ocr(image_paths: list[Path], quiet: bool = False) -> dict[Path, list[str]]:
    """Run the local `ocr` binary on one or more images and return lines per path."""
    if not image_paths:
        return {}
    if not quiet:
        print(f"Running OCR on {len(image_paths)} image(s)...", file=sys.stderr, flush=True)
    cmd = ["ocr", *[str(p) for p in image_paths]]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except FileNotFoundError:
        sys.exit("ocr command not found in PATH")
    except subprocess.CalledProcessError as exc:
        sys.exit(f"ocr failed: {exc.stderr.strip() or exc.returncode}")

    out = proc.stdout
    if len(image_paths) == 1:
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        return {image_paths[0]: lines}

    grouped: dict[Path, list[str]] = {p: [] for p in image_paths}
    current: Path | None = None
    path_by_str = {str(p): p for p in image_paths}
    for raw in out.splitlines():
        line = raw.strip()
        if line.startswith("==> ") and line.endswith(" <=="):
            header = line[4:-4].strip()
            current = path_by_str.get(header)
            continue
        if current is not None and line:
            grouped[current].append(line)
    return grouped


def cmd_pouch_ingest(a: argparse.Namespace) -> None:
    """Ingest a sequence of front/back pouch images via OCR, layout rules, and image archiving."""
    image_paths = [Path(p) for p in a.images]
    for p in image_paths:
        if not p.exists():
            sys.exit(f"image not found: {p}")

    step = a.pair_size
    if step < 1:
        sys.exit("--pair-size must be >= 1")

    ocr_map = run_ocr(image_paths, quiet=a.quiet)
    plants_dir = DATA / "plants"
    plants_dir.mkdir(parents=True, exist_ok=True)
    existing = load_plants()

    total_groups = (len(image_paths) + step - 1) // step
    created_or_updated: list[tuple[str, str, str]] = []
    for idx, i in enumerate(range(0, len(image_paths), step), start=1):
        group = image_paths[i : i + step]
        if not a.quiet:
            print(f"[{idx}/{total_groups}] Processing {', '.join(p.name for p in group)}", file=sys.stderr)
        combined_lines: list[str] = []
        for img in group:
            combined_lines.extend(ocr_map.get(img, []))

        parsed = parse_pouch_lines(combined_lines, layout=a.layout)
        name = a.name or parsed.get("name") or group[0].stem
        slug = slugify(a.slug or parsed.get("base_name") or name)
        if not slug or not re.fullmatch(r"[a-z0-9-]+", slug):
            sys.exit(f"invalid slug derived from {name!r}")

        record: dict = dict(existing.get(slug, {}))
        record["name"] = name
        for k, v in parsed.items():
            if k == "name":
                continue
            if k not in record or a.overwrite:
                record[k] = v
        if a.supplier:
            record["supplier"] = a.supplier
        if a.source:
            record["source"] = a.source

        pic_src = Path(a.image) if a.image else group[0]
        if not a.no_image:
            rel_img = archive_plant_image(pic_src, slug, crop=a.crop, crop_hint=getattr(a, "crop_hint", "narrow"))
            record["image"] = rel_img

        if not a.dry_run:
            write_toml(plants_dir / f"{slug}.toml", record)
        created_or_updated.append((slug, record["name"], record.get("image", "-")))

    table(
        [{"slug": s, "name": n, "image": im} for s, n, im in created_or_updated],
        ["slug", "name", "image"],
    )

def _parse_month_span(text: str) -> list[int]:
    """Extract month numbers (1-12) from phrases like 'mar-apr', '3-5', or 'jun-aug'."""
    month_map = {
        "jan": 1, "januari": 1,
        "feb": 2, "februari": 2,
        "mar": 3, "mars": 3,
        "apr": 4, "april": 4,
        "maj": 5, "may": 5,
        "jun": 6, "juni": 6,
        "jul": 7, "juli": 7,
        "aug": 8, "augusti": 8,
        "sep": 9, "september": 9,
        "okt": 10, "oktober": 10, "oct": 10,
        "nov": 11, "november": 11,
        "dec": 12, "december": 12,
    }
    lower = text.lower()
    tokens: list[str] = []
    for m in re.finditer(r"\b(\d{1,2}|[a-zåäö]+)\s*(?:-|–|—|till|to)\s*(\d{1,2}|[a-zåäö]+)\b", lower):
        a_raw, b_raw = m.group(1), m.group(2)
        a_num = int(a_raw) if a_raw.isdigit() else month_map.get(a_raw)
        b_num = int(b_raw) if b_raw.isdigit() else month_map.get(b_raw)
        if a_num and b_num and 1 <= a_num <= 12 and 1 <= b_num <= 12:
            if a_num <= b_num:
                rng = range(a_num, b_num + 1)
            else:
                rng = list(range(a_num, 13)) + list(range(1, b_num + 1))
            tokens.extend(str(x) for x in rng)
    for m in re.finditer(r"\b(1[0-2]|[1-9])\b", lower):
        tokens.append(m.group(1))
    for word, num in month_map.items():
        if re.search(rf"\b{re.escape(word)}\b", lower):
            tokens.append(str(num))
    return months(",".join(tokens)) if tokens else []


def parse_pouch_lines(lines: list[str], layout: str = "generic") -> dict:
    """Heuristically extract plant fields from OCR lines using a layout profile."""
    profile = LAYOUT_PROFILES.get(layout, LAYOUT_PROFILES["generic"])
    data: dict = {}
    if profile.get("supplier"):
        data["supplier"] = profile["supplier"]

    # Latin binomial heuristic: two capitalized/alpha words, often italicized/parenthesized
    for line in lines:
        m_latin = re.search(r"\b([A-ZÅÄÖ][a-zåäö]{2,})\s+([a-zåäö]{2,}(?:\s+[a-zåäö]{2,})?)\b", line)
        if m_latin and "latin" not in data:
            candidate = f"{m_latin.group(1)} {m_latin.group(2)}"
            if not any(w in candidate.lower() for w in ("förodling", "direktsådd", "blomning", "impecta")):
                data["latin"] = candidate
                break

    # Height in cm
    for line in lines:
        m_h = re.search(r"(?:höjd|height)?[:\s]*(\d{2,3})\s*cm\b", line.lower())
        if m_h:
            data["height_cm"] = int(m_h.group(1))
            break

    # Sun exposure
    joined_lower = " ".join(lines).lower()
    if any(k in joined_lower for k in ("sol", "full sun", "soligt")):
        data["sun"] = "full"
    elif any(k in joined_lower for k in ("halvskugga", "partial")):
        data["sun"] = "partial"
    elif any(k in joined_lower for k in ("skugga", "shade")):
        data["sun"] = "shade"

    # Months by layout hints
    for field, hints in profile["month_hints"].items():
        collected: list[int] = []
        for idx, line in enumerate(lines):
            ll = line.lower()
            if any(h in ll for h in hints):
                window = line
                if idx + 1 < len(lines):
                    window = f"{window} {lines[idx + 1]}"
                collected.extend(_parse_month_span(window))
        if collected:
            data[field] = sorted(set(collected))

    # Name fallback: first substantial non-header line that isn't purely numeric or latin
    for line in lines:
        cleaned = line.strip("•-*· ")
        if len(cleaned) < 2 or cleaned.isdigit():
            continue
        if data.get("latin") and cleaned.lower() == data["latin"].lower():
            continue
        if re.fullmatch(r"[0-9\s\-–,./]+", cleaned):
            continue
        data["name"] = cleaned
        break

    return data


def _get_image_dimensions(src: Path) -> tuple[int, int]:
    """Return (width, height) in pixels using macOS `sips`."""
    try:
        proc = subprocess.run(
            ["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(src)],
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError:
        sys.exit("sips command not found (required for image cropping/conversion)")
    except subprocess.CalledProcessError as exc:
        sys.exit(f"sips failed inspecting {src}: {exc.stderr.strip() or exc.returncode}")

    w = h = 0
    for line in proc.stdout.splitlines():
        parts = line.strip().split(":")
        if len(parts) == 2:
            key, val = parts[0].strip(), parts[1].strip()
            if key == "pixelWidth" and val.isdigit():
                w = int(val)
            elif key == "pixelHeight" and val.isdigit():
                h = int(val)
    if w <= 0 or h <= 0:
        sys.exit(f"could not determine pixel dimensions for {src}")
    return w, h


def _parse_crop_box(spec: str, img_w: int, img_h: int) -> tuple[int, int, int, int]:
    """Parse 'x,y,w,h' as pixels (ints) or normalized 0..1 floats into pixel (x, y, w, h)."""
    parts = [p.strip() for p in spec.split(",")]
    if len(parts) != 4:
        sys.exit("crop box must have 4 comma-separated values: X,Y,W,H")
    try:
        vals = [float(p) for p in parts]
    except ValueError:
        sys.exit("crop box values must be numbers")
    x, y, w, h = vals
    if all(0.0 <= v <= 1.0 for v in vals) and any(isinstance(v, float) and "." in p for v, p in zip(vals, parts)):
        px, py, pw, ph = int(round(x * img_w)), int(round(y * img_h)), int(round(w * img_w)), int(round(h * img_h))
    else:
        px, py, pw, ph = int(round(x)), int(round(y)), int(round(w)), int(round(h))
    if pw <= 0 or ph <= 0 or px < 0 or py < 0 or px + pw > img_w or py + ph > img_h:
        sys.exit(f"invalid crop box ({px},{py},{pw},{ph}) for image size {img_w}x{img_h}")
    return px, py, pw, ph


def archive_plant_image(src: Path, slug: str, crop: str | None = None) -> str:
    """Copy (and optionally crop) an image into DATA/media/plants/<slug>.<ext>.

    Returns the path relative to DATA (e.g. 'media/plants/slug.jpg').
    """
    if not src.exists():
        sys.exit(f"image not found: {src}")
    dest_dir = DATA / MEDIA_DIR_NAME
    dest_dir.mkdir(parents=True, exist_ok=True)

    ext = src.suffix.lower()
    if ext == ".heic" and crop:
        ext = ".jpg"
    if not ext:
        ext = ".jpg"

    dest = dest_dir / f"{slug}{ext}"
    if crop:
        img_w, img_h = _get_image_dimensions(src)
        cx, cy, cw, ch = _parse_crop_box(crop, img_w, img_h)
        fmt_args = ["-s", "format", "jpeg"] if ext in (".jpg", ".jpeg") else []
        try:
            subprocess.run(
                [
                    "sips",
                    *fmt_args,
                    "--cropToHeightWidth",
                    str(ch),
                    str(cw),
                    "--cropOffset",
                    str(cy),
                    str(cx),
                    str(src),
                    "--out",
                    str(dest),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        except FileNotFoundError:
            sys.exit("sips command not found (required for image cropping)")
        except subprocess.CalledProcessError as exc:
            sys.exit(f"sips crop failed for {src}: {exc.stderr.strip() or exc.returncode}")
    else:
        shutil.copy2(src, dest)

    return f"{MEDIA_DIR_NAME}/{dest.name}"


def cmd_pouch_ingest(a: argparse.Namespace) -> None:
    """Ingest a sequence of front/back pouch images via OCR, layout rules, and image archiving."""
    image_paths = [Path(p) for p in a.images]
    for p in image_paths:
        if not p.exists():
            sys.exit(f"image not found: {p}")

    step = a.pair_size
    if step < 1:
        sys.exit("--pair-size must be >= 1")

    ocr_map = run_ocr(image_paths, quiet=a.quiet)
    plants_dir = DATA / "plants"
    plants_dir.mkdir(parents=True, exist_ok=True)
    existing = load_plants()

    total_groups = (len(image_paths) + step - 1) // step
    created_or_updated: list[tuple[str, str, str]] = []
    for idx, i in enumerate(range(0, len(image_paths), step), start=1):
        group = image_paths[i : i + step]
        if not a.quiet:
            print(f"[{idx}/{total_groups}] Processing {', '.join(p.name for p in group)}", file=sys.stderr)
        combined_lines: list[str] = []
        for img in group:
            combined_lines.extend(ocr_map.get(img, []))

        parsed = parse_pouch_lines(combined_lines, layout=a.layout)
        name = a.name or parsed.get("name") or group[0].stem
        slug = slugify(a.slug or name)
        if not slug or not re.fullmatch(r"[a-z0-9-]+", slug):
            sys.exit(f"invalid slug derived from {name!r}")

        record: dict = dict(existing.get(slug, {}))
        record["name"] = name
        for k, v in parsed.items():
            if k == "name":
                continue
            if k not in record or a.overwrite:
                record[k] = v
        if a.supplier:
            record["supplier"] = a.supplier
        if a.source:
            record["source"] = a.source

        pic_src = Path(a.image) if a.image else group[0]
        if not a.no_image:
            rel_img = archive_plant_image(pic_src, slug, crop=a.crop, crop_hint=getattr(a, "crop_hint", "narrow"))
            record["image"] = rel_img

        if not a.dry_run:
            write_toml(plants_dir / f"{slug}.toml", record)
        created_or_updated.append((slug, record["name"], record.get("image", "-")))

    table(
        [{"slug": s, "name": n, "image": im} for s, n, im in created_or_updated],
        ["slug", "name", "image"],
    )


def cmd_plant_crop(a: argparse.Namespace) -> None:
    """Crop and archive a flower/plant picture for an existing plant slug."""
    need_plant(a.slug)
    src = Path(a.image)
    rel_img = archive_plant_image(src, a.slug, crop=a.crop)
    plants_dir = DATA / "plants"
    path = plants_dir / f"{a.slug}.toml"
    record = load_plants()[a.slug]
    record["image"] = rel_img
    if not a.dry_run:
        write_toml(path, record)
    print(f"{a.slug}: image -> {rel_img}")


def _clean_ocr_name(line: str) -> str:
    s = re.sub(r"\s+", " ", line.strip("•-*·'\" "))
    return s


def parse_pouch_lines(lines: list[str], layout: str = "generic") -> dict:
    """Extract plant fields from OCR lines using layout-aware rules for Impecta and generic pouches."""
    profile = LAYOUT_PROFILES.get(layout, LAYOUT_PROFILES["generic"])
    data: dict = {}
    if profile.get("supplier"):
        data["supplier"] = profile["supplier"]

    joined_lower = " ".join(lines).lower()
    if "impecta" in joined_lower and "supplier" not in data:
        data["supplier"] = "Impecta"

    # 1. Latin binomial: two alpha words where second is lowercase (e.g. 'Petroselinum crispum'),
    #    avoiding 'Sista förs', 'Batch EZ07', Swedish UI labels, etc.
    for line in lines:
        for m in re.finditer(r"\b([A-ZÅÄÖ][a-zåäö]{2,})\s+([a-zåäö]{3,})\b", line):
            w1, w2 = m.group(1), m.group(2)
            pair_lower = f"{w1.lower()} {w2.lower()}"
            if any(bad in pair_lower or bad in line.lower() for bad in _NON_LATIN_PHRASES):
                continue
            if w1.lower() in {"batch", "sista", "månad", "såtid", "skördetid", "växtläge", "impecta", "fröhandel"}:
                continue
            data["latin"] = f"{w1} {w2}"
            break
        if "latin" in data:
            break

    # 2. Cultivar in quotes like 'Wega'
    cultivar: str | None = None
    for line in lines:
        m_cult = re.search(r"['’]([A-ZÅÄÖa-zåäö0-9 -]{2,30})['’]", line)
        if m_cult:
            cultivar = m_cult.group(1).strip()
            break

    # 3. Height in cm
    for line in lines:
        m_h = re.search(r"(?:höjd|height)?[:\s]*(\d{2,3})\s*cm\b", line.lower())
        if m_h:
            data["height_cm"] = int(m_h.group(1))
            break

    # 4. Sun exposure
    if any(k in joined_lower for k in ("full sol", "full sun", "soligt")):
        data["sun"] = "full"
    elif any(k in joined_lower for k in ("halvskugga", "partial")):
        data["sun"] = "partial"
    elif any(k in joined_lower for k in ("skugga", "shade")):
        data["sun"] = "shade"

    # 5. Kind heuristic (herb / vegetable vs default flower)
    if any(h in joined_lower for h in _HERB_HINTS):
        data["kind"] = "herb"
    elif any(h in joined_lower for h in _VEG_HINTS):
        data["kind"] = "vegetable"

    # 6. Months from explicit spans/hints (e.g. 'inomhus i mars-april' -> sow_indoor)
    for field, hints in profile["month_hints"].items():
        collected: list[int] = []
        for idx, line in enumerate(lines):
            ll = line.lower()
            if any(h in ll for h in hints):
                window = f"{line} {lines[idx + 1]}" if idx + 1 < len(lines) else line
                collected.extend(_parse_month_span(window))
        if collected:
            data[field] = sorted(set(collected))

    # Also check 'inomhus i <month-span>' for indoor sowing
    if "sow_indoor" not in data:
        m_indoor = re.search(
            r"inomhus\s+(?:i\s+)?([a-zåäö0-9\-–—]+(?:\s*(?:-|–|—|till|to)\s*[a-zåäö0-9]+)?)",
            joined_lower,
        )
        if m_indoor:
            span = _parse_month_span(m_indoor.group(1))
            if span:
                data["sow_indoor"] = span

    # 7. Name selection: for Impecta pouches, prefer multi-word capitalized title lines
    #    (like 'Persilja Krusbladig') over single-word labels ('Direktsådd') or 'Impecta Fröhandel'.
    best_name: str | None = None
    fallback_name: str | None = None
    latin_lower = data.get("latin", "").lower()

    for line in lines:
        cleaned = _clean_ocr_name(line)
        if not cleaned or len(cleaned) < 2:
            continue
        ll = cleaned.lower()
        if ll == latin_lower:
            continue
        if re.fullmatch(r"[0-9\s\-–,./%]+", cleaned):
            continue
        if any(
            skip in ll
            for skip in (
                "impecta fröhandel",
                "den naturliga frökällan",
                "sista förs",
                "batch:",
                "lågsta garanterad",
                "eu:s regler",
                "mer information",
                "växtläge",
                "härdighet",
                "månad",
                "såtid",
                "skördetid",
                "odling:",
                "0-9",
            )
        ):
            continue
        if fallback_name is None and ll != "direktsådd":
            fallback_name = cleaned
        # Title-cased variety lines typically have 2+ words and aren't a single action word
        if len(cleaned.split()) >= 2 and not ll.startswith(("sås ", "skördas ", "går ", "blir ")):
            best_name = cleaned
            break

    chosen_name = best_name or fallback_name or (lines[0] if lines else "")
    if chosen_name and cultivar and cultivar.lower() not in chosen_name.lower():
        data["name"] = f"{chosen_name} '{cultivar}'"
    elif chosen_name:
        data["name"] = chosen_name

    # Collect compact notes if cultivar or cultivation summary is helpful
    notes_parts: list[str] = []
    for line in lines:
        if any(k in line.lower() for k in ("frysa", "blötläggning", "tvåårig", "ettårig", "flerårig")):
            notes_parts.append(line.strip())
    if notes_parts:
        data["notes"] = " ".join(notes_parts[:2])

    return data


def parse_pouch_lines(lines: list[str], layout: str = "generic") -> dict:
    """Extract plant fields from OCR lines, keeping full descriptive notes and raw ocr_text."""
    profile = LAYOUT_PROFILES.get(layout, LAYOUT_PROFILES["generic"])
    data: dict = {}
    if profile.get("supplier"):
        data["supplier"] = profile["supplier"]

    joined_lower = " ".join(lines).lower()
    if "impecta" in joined_lower and "supplier" not in data:
        data["supplier"] = "Impecta"

    # 1. Latin binomial
    for line in lines:
        for m in re.finditer(r"\b([A-ZÅÄÖ][a-zåäö]{2,})\s+([a-zåäö]{3,})\b", line):
            w1, w2 = m.group(1), m.group(2)
            pair_lower = f"{w1.lower()} {w2.lower()}"
            if any(bad in pair_lower or bad in line.lower() for bad in _NON_LATIN_PHRASES):
                continue
            if w1.lower() in {"batch", "sista", "månad", "såtid", "skördetid", "växtläge", "impecta", "fröhandel"}:
                continue
            data["latin"] = f"{w1} {w2}"
            break
        if "latin" in data:
            break

    # 2. Cultivar in quotes like 'Wega'
    cultivar: str | None = None
    for line in lines:
        m_cult = re.search(r"['’]([A-ZÅÄÖa-zåäö0-9 -]{2,30})['’]", line)
        if m_cult:
            cultivar = m_cult.group(1).strip()
            break

    # 3. Height in cm (distinguish height from spacing/depth if possible; first 2-3 digit cm is height on Impecta)
    for line in lines:
        m_h = re.search(r"(?:höjd|height)?[:\s]*(\d{2,3})\s*cm\b", line.lower())
        if m_h:
            data["height_cm"] = int(m_h.group(1))
            break

    # 4. Sun exposure
    if any(k in joined_lower for k in ("full sol", "full sun", "soligt")):
        data["sun"] = "full"
    elif any(k in joined_lower for k in ("halvskugga", "partial")):
        data["sun"] = "partial"
    elif any(k in joined_lower for k in ("skugga", "shade")):
        data["sun"] = "shade"

    # 5. Kind heuristic
    if any(h in joined_lower for h in _HERB_HINTS):
        data["kind"] = "herb"
    elif any(h in joined_lower for h in _VEG_HINTS):
        data["kind"] = "vegetable"

    # 6. Months from explicit spans/hints
    for field, hints in profile["month_hints"].items():
        collected: list[int] = []
        for idx, line in enumerate(lines):
            ll = line.lower()
            if any(h in ll for h in hints):
                window = f"{line} {lines[idx + 1]}" if idx + 1 < len(lines) else line
                collected.extend(_parse_month_span(window))
        if collected:
            data[field] = sorted(set(collected))

    if "sow_indoor" not in data:
        m_indoor = re.search(
            r"inomhus\s+(?:i\s+)?([a-zåäö0-9\-–—]+(?:\s*(?:-|–|—|till|to)\s*[a-zåäö0-9]+)?)",
            joined_lower,
        )
        if m_indoor:
            span = _parse_month_span(m_indoor.group(1))
            if span:
                data["sow_indoor"] = span

    # 7. Name selection
    best_name: str | None = None
    fallback_name: str | None = None
    latin_lower = data.get("latin", "").lower()

    for line in lines:
        cleaned = _clean_ocr_name(line)
        if not cleaned or len(cleaned) < 2:
            continue
        ll = cleaned.lower()
        if ll == latin_lower:
            continue
        if re.fullmatch(r"[0-9\s\-–,./%]+", cleaned):
            continue
        if any(skip in ll for skip in _BOILERPLATE_SUBSTRINGS) or any(
            skip in ll for skip in ("sista förs", "batch:", "härdighet", "odling:", "0-9")
        ):
            continue
        if fallback_name is None and ll != "direktsådd":
            fallback_name = cleaned
        if len(cleaned.split()) >= 2 and not ll.startswith(("sås ", "skördas ", "går ", "blir ")):
            best_name = cleaned
            break

    chosen_name = best_name or fallback_name or (lines[0] if lines else "")
    if chosen_name and cultivar and cultivar.lower() not in chosen_name.lower():
        data["name"] = f"{chosen_name} '{cultivar}'"
    elif chosen_name:
        data["name"] = chosen_name

    # 8. Full descriptive notes (uncropped): keep cultivation prose & icon metrics, drop address/barcode boilerplate
    note_lines: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        sl = s.lower()
        if any(b in sl for b in _BOILERPLATE_SUBSTRINGS):
            continue
        if re.fullmatch(r"[0-9\s>|]+", s):  # barcode / grid numbers
            continue
        if s == chosen_name or (latin_lower and sl == latin_lower):
            continue
        note_lines.append(s)

    if note_lines:
        data["notes"] = "\n".join(note_lines)

    # 9. Raw OCR lines preserved verbatim (deduplicated in order) for easy inspection/editing
    seen: set[str] = set()
    raw_kept: list[str] = []
    for raw in lines:
        s = raw.strip()
        if s and s not in seen:
            seen.add(s)
            raw_kept.append(s)
    if raw_kept:
        data["ocr_text"] = raw_kept

    return data


def _ensure_rect_unskew_bin() -> Path:
    """Compile the Swift Vision+CoreImage rectangle unskew helper into ~/.cache/garden/."""
    cache_dir = Path.home() / ".cache" / "garden"
    cache_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(_RECT_UNSKEW_SWIFT.encode("utf-8")).hexdigest()[:12]
    bin_path = cache_dir / f"rect-unskew-{digest}"
    if bin_path.exists():
        return bin_path

    src_path = cache_dir / f"rect-unskew-{digest}.swift"
    src_path.write_text(_RECT_UNSKEW_SWIFT, encoding="utf-8")
    try:
        subprocess.run(
            ["swiftc", "-O", str(src_path), "-o", str(bin_path)],
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError:
        sys.exit("swiftc not found (required for automatic rectangle detection/unskewing)")
    except subprocess.CalledProcessError as exc:
        sys.exit(f"failed compiling rect-unskew helper: {exc.stderr.strip() or exc.returncode}")
    return bin_path


def detect_and_unskew_image(src: Path, dest: Path) -> bool:
    """Detect a rectangular region in `src`, perspective-unskew it into `dest`, and return True on success."""
    bin_path = _ensure_rect_unskew_bin()
    proc = subprocess.run([str(bin_path), str(src), str(dest)], capture_output=True, text=True)
    if proc.returncode == 0:
        return True
    if proc.returncode == 3:
        return False
    sys.exit(f"rect-unskew failed for {src}: {proc.stderr.strip() or proc.returncode}")


def archive_plant_image(
    src: Path,
    slug: str,
    crop: str | None = None,
    auto_rect: bool = False,
) -> str:
    """Copy, crop, or auto-detect+unskew an image into DATA/media/plants/<slug>.<ext>."""
    if not src.exists():
        sys.exit(f"image not found: {src}")
    dest_dir = DATA / MEDIA_DIR_NAME
    dest_dir.mkdir(parents=True, exist_ok=True)

    ext = src.suffix.lower()
    if ext == ".heic" and (crop or auto_rect):
        ext = ".jpg"
    if not ext:
        ext = ".jpg"

    dest = dest_dir / f"{slug}{ext}"
    if crop:
        img_w, img_h = _get_image_dimensions(src)
        cx, cy, cw, ch = _parse_crop_box(crop, img_w, img_h)
        fmt_args = ["-s", "format", "jpeg"] if ext in (".jpg", ".jpeg") else []
        try:
            subprocess.run(
                [
                    "sips",
                    *fmt_args,
                    "--cropToHeightWidth",
                    str(ch),
                    str(cw),
                    "--cropOffset",
                    str(cy),
                    str(cx),
                    str(src),
                    "--out",
                    str(dest),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        except FileNotFoundError:
            sys.exit("sips command not found (required for image cropping)")
        except subprocess.CalledProcessError as exc:
            sys.exit(f"sips crop failed for {src}: {exc.stderr.strip() or exc.returncode}")
    elif auto_rect and detect_and_unskew_image(src, dest):
        pass
    else:
        shutil.copy2(src, dest)

    return f"{MEDIA_DIR_NAME}/{dest.name}"


def _extract_prose_blocks(lines: list[str]) -> tuple[str | None, str | None]:
    """Split Impecta/pouch prose into (notes, growing).

    `notes` starts at the variety description (e.g. 'Förtjusande pastellmix...')
    and ends right before 'Odling:' (e.g. '...samt till snitt.').
    `growing` starts at the cultivation instructions ('Förkultiveras...' / 'Odling: ...')
    and ends at the final cultivation sentence (e.g. '...för längre blomning.').
    """
    cleaned_lines = [re.sub(r"\s+", " ", ln.strip()) for ln in lines if ln.strip()]

    desc_start_idx: int | None = None
    odling_idx: int | None = None
    end_idx: int | None = None

    for i, ln in enumerate(cleaned_lines):
        ll = ln.lower()
        if desc_start_idx is None and (
            ll.startswith("förtjusande ")
            or (
                len(ln) >= 35
                and re.search(r"[.!?]", ln)
                and not ll.startswith(("odling:", "förkultiveras ", "sås ", "skördas ", "lågsta "))
                and not any(
                    bad in ll
                    for bad in (
                        "impecta",
                        "batch:",
                        "sista förs",
                        "månad",
                        "såtid",
                        "blomtid",
                        "skördetid",
                        "växtläge",
                        "härdighet",
                        "grobarhet",
                        "eu-kvalitet",
                        "eu:s regler",
                        "fsc",
                        "paper | supporting",
                    )
                )
            )
        ):
            desc_start_idx = i

        if odling_idx is None and (
            "odling:" in ll
            or ll.startswith("förkultiveras inomhus")
            or ll.startswith("förkultiveras ")
        ):
            odling_idx = i

        if end_idx is None and odling_idx is not None and i >= odling_idx:
            if any(
                stop in ll
                for stop in (
                    "månad",
                    "såtid",
                    "blomtid",
                    "skördetid",
                    "lågsta garanterad",
                    "eu-kvalitet",
                    "eu:s regler",
                    "impecta fröhandel",
                    "impecta.se",
                    "fsc",
                )
            ):
                end_idx = i

    if end_idx is None:
        end_idx = len(cleaned_lines)

    notes_str: str | None = None
    growing_str: str | None = None

    if desc_start_idx is not None:
        desc_end = odling_idx if (odling_idx is not None and odling_idx > desc_start_idx) else end_idx
        desc_parts = cleaned_lines[desc_start_idx:desc_end]
        if desc_parts:
            notes_str = re.sub(r"\s+", " ", " ".join(desc_parts)).strip()

    if odling_idx is not None and odling_idx < end_idx:
        grow_parts = list(cleaned_lines[odling_idx:end_idx])
        grow_parts[0] = re.sub(r"^odling:\s*", "", grow_parts[0], flags=re.IGNORECASE).strip()
        # Trim trailing partial sentence fragment after the last period/exclamation/question mark
        joined_grow = re.sub(r"\s+", " ", " ".join(grow_parts)).strip()
        m_last_punct = re.search(r"^(.*[.!?])(?:\s+[^.!?]{1,25})?$", joined_grow)
        if m_last_punct:
            joined_grow = m_last_punct.group(1).strip()
        if joined_grow:
            growing_str = joined_grow

    return notes_str, growing_str


def parse_pouch_lines(lines: list[str], layout: str = "generic") -> dict:
    """Extract plant fields from OCR lines, keeping clean `notes` and `growing` plus raw `ocr_text`."""
    profile = LAYOUT_PROFILES.get(layout, LAYOUT_PROFILES["generic"])
    data: dict = {}
    if profile.get("supplier"):
        data["supplier"] = profile["supplier"]

    joined_lower = " ".join(lines).lower()
    if "impecta" in joined_lower and "supplier" not in data:
        data["supplier"] = "Impecta"

    # 1. Latin binomial
    for line in lines:
        for m in re.finditer(r"\b([A-ZÅÄÖ][a-zåäö]{2,})\s+([a-zåäö]{3,})\b", line):
            w1, w2 = m.group(1), m.group(2)
            pair_lower = f"{w1.lower()} {w2.lower()}"
            if any(bad in pair_lower or bad in line.lower() for bad in _NON_LATIN_PHRASES):
                continue
            if w1.lower() in {"batch", "sista", "månad", "såtid", "blomtid", "skördetid", "växtläge", "impecta", "fröhandel"}:
                continue
            data["latin"] = f"{w1} {w2}"
            break
        if "latin" in data:
            break

    # 2. Cultivar in quotes like 'Beauty Coral Reef'
    cultivar: str | None = None
    for line in lines:
        m_cult = re.search(r"['’]([A-ZÅÄÖa-zåäö0-9 -]{2,35})['’]", line)
        if m_cult:
            cultivar = m_cult.group(1).strip()
            break

    # 3. Height in cm
    for line in lines:
        m_h = re.search(r"(?:höjd|height)?[:\s]*(\d{2,3})\s*cm\b", line.lower())
        if m_h:
            data["height_cm"] = int(m_h.group(1))
            break

    # 4. Sun exposure
    if any(k in joined_lower for k in ("full sol", "full sun", "soligt")):
        data["sun"] = "full"
    elif any(k in joined_lower for k in ("halvskugga", "partial")):
        data["sun"] = "partial"
    elif any(k in joined_lower for k in ("skugga", "shade")):
        data["sun"] = "shade"

    # 5. Kind heuristic
    if any(h in joined_lower for h in _HERB_HINTS):
        data["kind"] = "herb"
    elif any(h in joined_lower for h in _VEG_HINTS):
        data["kind"] = "vegetable"

    # 6. Months from explicit spans/hints
    for field, hints in profile["month_hints"].items():
        collected: list[int] = []
        for idx, line in enumerate(lines):
            ll = line.lower()
            if any(h in ll for h in hints):
                window = f"{line} {lines[idx + 1]}" if idx + 1 < len(lines) else line
                collected.extend(_parse_month_span(window))
        if collected:
            data[field] = sorted(set(collected))

    # 7. Base plant name (e.g. "Sommarflox") and optional cultivar suffix
    base_name: str | None = None
    latin_lower = data.get("latin", "").lower()
    cultivar_lower = (cultivar or "").lower()

    for line in lines:
        cleaned = _clean_ocr_name(line)
        if not cleaned or len(cleaned) < 3:
            continue
        ll = cleaned.lower()
        if ll == latin_lower or (cultivar_lower and ll == cultivar_lower):
            continue
        if re.fullmatch(r"[0-9\s>|.,/%-]+", cleaned):
            continue
        if any(
            skip in ll
            for skip in (
                "impecta",
                "fröhandel",
                "den naturliga frökällan",
                "batch:",
                "sista förs",
                "förkultivering",
                "direktsådd",
                "förodling",
                "blomning",
                "månad",
                "såtid",
                "blomtid",
                "skördetid",
                "växtläge",
                "härdighet",
                "odling:",
                "förtjusande",
                "mosskrusig",
                "grobarhet",
                "eu-kvalitet",
                "eu:s regler",
                "fsc",
            )
        ):
            continue
        # Title-cased plant name (often a single word like "Sommarflox" or two words like "Persilja Krusbladig")
        if re.fullmatch(r"[A-ZÅÄÖ][a-zåäö]+(?:\s+[A-ZÅÄÖa-zåäö]+)?", cleaned):
            base_name = cleaned
            break

    if base_name:
        data["name"] = f"{base_name} - {cultivar}" if cultivar else base_name
    elif cultivar:
        data["name"] = cultivar
    elif lines:
        data["name"] = _clean_ocr_name(lines[0])

    # 8. Notes & growing prose blocks
    notes_str, growing_str = _extract_prose_blocks(lines)
    if notes_str:
        data["notes"] = notes_str
    if growing_str:
        data["growing"] = growing_str

    # 9. Verbatim OCR lines preserved in ocr_text
    seen: set[str] = set()
    raw_kept: list[str] = []
    for raw in lines:
        s = raw.strip()
        if s and s not in seen:
            seen.add(s)
            raw_kept.append(s)
    if raw_kept:
        data["ocr_text"] = raw_kept

    return data


def _apply_hint_window(
    dest: Path,
    hint: str,
) -> None:
    """Constrain `dest` in-place to the `CROP_HINTS[hint]` window using `sips`."""
    cx_norm, cy_norm, mw_norm, mh_norm = CROP_HINTS.get(hint, CROP_HINTS["narrow"])
    img_w, img_h = _get_image_dimensions(dest)

    win_w = max(1, int(round(mw_norm * img_w)))
    win_h = max(1, int(round(mh_norm * img_h)))
    left = max(0, min(img_w - win_w, int(round(cx_norm * img_w - win_w / 2))))
    top = max(0, min(img_h - win_h, int(round(cy_norm * img_h - win_h / 2))))

    if win_w == img_w and win_h == img_h and left == 0 and top == 0:
        return

    ext = dest.suffix.lower()
    fmt_args = ["-s", "format", "jpeg"] if ext in (".jpg", ".jpeg") else []
    try:
        subprocess.run(
            [
                "sips",
                *fmt_args,
                "--cropToHeightWidth",
                str(win_h),
                str(win_w),
                "--cropOffset",
                str(top),
                str(left),
                str(dest),
                "--out",
                str(dest),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError:
        sys.exit("sips command not found (required for image cropping)")
    except subprocess.CalledProcessError as exc:
        sys.exit(f"sips hint crop failed for {dest}: {exc.stderr.strip() or exc.returncode}")


def archive_plant_image(
    src: Path,
    slug: str,
    crop: str | None = None,
    auto_rect: bool = False,
    crop_hint: str = "narrow",
) -> str:
    """Copy, crop, or auto-detect+unskew an image into DATA/media/plants/<slug>.<ext>."""
    if not src.exists():
        sys.exit(f"image not found: {src}")
    dest_dir = DATA / MEDIA_DIR_NAME
    dest_dir.mkdir(parents=True, exist_ok=True)

    ext = src.suffix.lower()
    if ext == ".heic" and (crop or auto_rect):
        ext = ".jpg"
    if not ext:
        ext = ".jpg"

    dest = dest_dir / f"{slug}{ext}"
    if crop:
        img_w, img_h = _get_image_dimensions(src)
        cx, cy, cw, ch = _parse_crop_box(crop, img_w, img_h)
        fmt_args = ["-s", "format", "jpeg"] if ext in (".jpg", ".jpeg") else []
        try:
            subprocess.run(
                [
                    "sips",
                    *fmt_args,
                    "--cropToHeightWidth",
                    str(ch),
                    str(cw),
                    "--cropOffset",
                    str(cy),
                    str(cx),
                    str(src),
                    "--out",
                    str(dest),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        except FileNotFoundError:
            sys.exit("sips command not found (required for image cropping)")
        except subprocess.CalledProcessError as exc:
            sys.exit(f"sips crop failed for {src}: {exc.stderr.strip() or exc.returncode}")
    elif auto_rect and detect_and_unskew_image(src, dest):
        _apply_hint_window(dest, crop_hint)
    else:
        shutil.copy2(src, dest)
        if auto_rect:
            _apply_hint_window(dest, crop_hint)

    return f"{MEDIA_DIR_NAME}/{dest.name}"


def main(argv=None):
    a = build_parser().parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()


