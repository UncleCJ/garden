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

DATA = Path(os.environ.get("GARDEN_DATA", Path(__file__).resolve().parent / "data"))
PLANTS = DATA / "plants"
CSV_SCHEMAS = {
    "sowings": ["date", "plant", "qty", "where", "note"],
    "journal": ["date", "plant", "tags", "text"],
    "batches": ["id", "date", "kind", "product", "quantity", "unit",
                "ingredients", "rating", "note"],
}
PLANT_KEYS = ["name", "latin", "kind", "supplier", "source", "colors",
              "cut_flower", "sow_indoor", "sow_outdoor", "harvest",
              "sun", "height_cm", "notes", "qty"]
MONTHS = "jan feb mar apr maj jun jul aug sep okt nov dec".split()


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
    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()
