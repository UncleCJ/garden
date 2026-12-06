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
import subprocess
import sys
import tomllib
from pathlib import Path
import json
from dataclasses import dataclass
import difflib
import unicodedata


DATA = Path(os.environ.get("GARDEN_DATA", Path(__file__).resolve().parent / "data"))
PLANTS = DATA / "plants"
MEDIA_DIR_NAME = "media/plants"
CSV_SCHEMAS = {
    "sowings": ["date", "plant", "qty", "where", "note"],
    "journal": ["date", "plant", "tags", "text"],
    "batches": ["id", "date", "kind", "product", "quantity", "unit",
                "ingredients", "rating", "note"],
}

PLANT_KEYS = [
    "name", "latin", "kind", "supplier", "source", "colors", "cut_flower",
    "sow_indoor", "sow_outdoor", "harvest", "sun", "height_cm", "notes",
    "qty", "growing", "image", "ocr_text",
]

MONTHS = "jan feb mar apr maj jun jul aug sep okt nov dec".split()

POUCH_IMAGE = Path(__file__).resolve().parent / "tools" / "pouch-image"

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


# ---------- pouch: ocr --------------------------------------------------------
LOW_CONFIDENCE = 0.5   # lines below this are counted as "unsure" in the ingest table


@dataclass(frozen=True)
class OcrLine:
    text: str
    confidence: float
    box: tuple[float, float, float, float]   # x, y, w, h: 0-1 of the upright image, origin top-left


@dataclass(frozen=True)
class OcrPage:
    path: Path
    width: int
    height: int
    lines: tuple[OcrLine, ...]


def run_ocr(image_paths: list[Path], quiet: bool = False) -> dict[Path, OcrPage]:
    """Run `ocr --json` once on all images; text, confidence and position for every line."""
    if not image_paths:
        return {}
    if not quiet:
        print(f"Running OCR on {len(image_paths)} image(s)...", file=sys.stderr, flush=True)
    try:
        proc = subprocess.run(["ocr", "--json", *map(str, image_paths)], capture_output=True, text=True)
    except FileNotFoundError:
        sys.exit("ocr command not found in PATH")
    try:
        entries = json.loads(proc.stdout)
    except json.JSONDecodeError:
        sys.exit(f"ocr failed (needs the ocr with --json): {proc.stderr.strip() or proc.returncode}")
    if len(entries) != len(image_paths):
        sys.exit(f"ocr returned {len(entries)} results for {len(image_paths)} images")
    pages = {}
    for path, e in zip(image_paths, entries):
        if "error" in e:
            sys.exit(f"ocr: {path}: {e['error']}")
        lines = tuple(OcrLine(ln["text"], float(ln["confidence"]), tuple(ln["box"])) for ln in e["lines"])
        pages[path] = OcrPage(path, int(e["width"]), int(e["height"]), lines)
    return pages


# ---------- pouch: layouts & parsing -----------------------------------------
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
        "name_after": r"\d{4,5}",      # the plant name is the line after the article number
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


def _fold(text: str) -> str:
    """Lowercase without accents, for matching OCR text: 'Såtid', 'Sâtid', 'Satid' -> 'satid'."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


_BADGES = {_fold(s) for s in ("eko", "ekologisk", "krav", "f1", "nyhet", "frö", "handel")}


def _fix_case(text: str) -> str:
    """'LeJongap' -> 'Lejongap'; all-caps words like 'EKO' or 'F1' are left alone."""
    return " ".join(
        w[0] + w[1:].lower() if w[1:] != w[1:].lower() and w != w.upper() else w
        for w in text.split()
    )


def _title_candidates(page: OcrPage) -> list[OcrLine]:
    """Lines that could be the plant name: a few words, not a sentence, label, brand or badge."""
    brands = {_fold(p["supplier"]) for p in LAYOUT_PROFILES.values() if p.get("supplier")}
    out = []
    for ln in page.lines:
        text = ln.text.strip()
        folded = _fold(text.strip(" .!"))
        if sum(c.isalpha() for c in text) < 3 or folded in _BADGES or _is_label(folded):
            continue
        if any(b in folded for b in brands):
            continue
        if len(text.split()) > 4 or re.search(r"[.,:;]\s|[.:]$", text):   # sentences, "Odling:"
            continue
        out.append(ln)
    return out


def _title_candidates(page: OcrPage) -> list[OcrLine]:
    """Lines that could be the plant name: real words, not a brand or badge."""
    brands = {p["supplier"].lower() for p in LAYOUT_PROFILES.values() if p.get("supplier")}
    return [
        ln for ln in page.lines
        if sum(c.isalpha() for c in ln.text) >= 3
        and ln.text.strip(" .!").lower() not in _BADGES
        and not any(b in ln.text.lower() for b in brands)
    ]


def title_line(page: OcrPage) -> str | None:
    """The tallest candidate text on a pouch front; usually the plant name."""
    candidates = _title_candidates(page)
    return _fix_case(max(candidates, key=lambda ln: ln.box[3]).text) if candidates else None


def pick_front(group: list[Path], pages: dict[Path, OcrPage]) -> Path:
    """The front: the photo with the least text (the back carries the instructions)."""
    return min(group, key=lambda p: len(pages[p].lines))


def pick_layout(lines: list[str]) -> str:
    """The layout whose supplier is named in the text, else 'generic'."""
    text = _fold(" ".join(lines))
    for name, prof in LAYOUT_PROFILES.items():
        if prof.get("supplier") and _fold(prof["supplier"]) in text:
            return name
    return "generic"


def front_name(page: OcrPage, layout: str) -> tuple[str | None, str | None]:
    """(name, article number) from a pouch front: the layout's rule if it has one, else title_line."""
    pattern = LAYOUT_PROFILES.get(layout, {}).get("name_after")
    if pattern:
        texts = [ln.text.strip() for ln in page.lines]
        for i, text in enumerate(texts):
            if re.fullmatch(pattern, text):
                for nxt in texts[i + 1:]:
                    if sum(c.isalpha() for c in nxt) >= 3 and not _is_label(_fold(nxt)):
                        return _fix_case(_clean_ocr_name(nxt)), text
                break
    return title_line(page), None


def picture_box(page: OcrPage, min_gap: float = 0.2, margin: float = 0.05) -> str | None:
    """X,Y,W,H (0-1 of the upright photo) of the tallest text-free band between lines of text.

    Pouch pictures carry little text, so that band, as wide as the text plus `margin`,
    is usually the picture. Narrow text (badges on the picture) is ignored.
    None if no band is at least `min_gap` of the photo's height.
    """
    lines = [ln for ln in page.lines if ln.box[2] >= 0.1]
    if len(lines) < 2:
        return None
    spans = sorted((ln.box[1], ln.box[1] + ln.box[3]) for ln in lines)
    gap, top, bottom = 0.0, 0.0, 0.0
    reach = spans[0][1]
    for t, b in spans[1:]:
        if t - reach > gap:
            gap, top, bottom = t - reach, reach, t
        reach = max(reach, b)
    if gap < min_gap:
        return None
    left = max(0.0, min(ln.box[0] for ln in lines) - margin)
    right = min(1.0, max(ln.box[0] + ln.box[2] for ln in lines) + margin)
    y, h = top + 0.01, bottom - top - 0.02
    return f"{left:.4f},{y:.4f},{right - left:.4f},{h:.4f}"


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


def _clean_ocr_name(line: str) -> str:
    s = re.sub(r"\s+", " ", line.strip("•-*·'\" "))
    return s


_NAME_SKIP = tuple(_fold(s) for s in (
    "impecta", "fröhandel", "den naturliga frökällan", "batch:", "sista förs",
    "förkultivering", "direktsådd", "förodling", "blomning", "månad", "såtid", "blomtid",
    "skördetid", "växtläge", "härdighet", "odling:", "grobarhet", "eu-kvalitet", "eu:s regler",
    "fsc", "mer information",
))


def _is_label(folded: str) -> bool:
    """A pouch label rather than a name, allowing for OCR misreadings ('Direktsadd', 'Förkultivenng')."""
    return (any(s in folded for s in _NAME_SKIP)
            or bool(difflib.get_close_matches(folded, _NAME_SKIP, n=1, cutoff=0.8)))


def _pouch_name(lines: list[str], title: str | None, latin: str | None, cultivar: str | None) -> str | None:
    """'Base - Cultivar': base from the front's title if known, else the first title-like line."""
    base = _clean_ocr_name(title) if title else None
    if not base:
        for line in lines:
            cleaned = _clean_ocr_name(line)
            folded = _fold(cleaned)
            if len(cleaned) < 3 or folded in (_fold(latin or ""), _fold(cultivar or "")) or _is_label(folded):
                continue
            if re.fullmatch(r"[A-ZÅÄÖ][a-zåäö]+(?:\s+[A-ZÅÄÖa-zåäö]+)?", cleaned):
                base = cleaned
                break
    if base and cultivar and _fold(cultivar) not in _fold(base):
        return f"{base} - {cultivar}"
    return base or cultivar or (_clean_ocr_name(lines[0]) if lines else None)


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


def parse_pouch_lines(lines: list[str], layout: str = "generic", title: str | None = None) -> dict:
    """Extract plant fields from OCR lines; `title` (largest text on the front) becomes the base name."""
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

    # 7. Name: the front's title (largest text) if known, else the first title-like line
    name = _pouch_name(lines, title, data.get("latin"), cultivar)
    if name:
        data["name"] = name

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


# ---------- pouch: images -----------------------------------------------------
def plant_image_path(slug: str) -> str:
    """Where a plant's picture lives, relative to DATA."""
    return f"{MEDIA_DIR_NAME}/{slug}.jpg"


def archive_plant_image(src: Path, slug: str, crop: str | None = None, snap: bool = False) -> str | None:
    """Write the picture as an upright JPEG to DATA/plant_image_path(slug) and return that path.

    crop: X,Y,W,H (0-1 fractions or whole pixels) of the upright photo; None keeps the whole photo.
    snap: after cropping, trim to the picture's edges; returns None if there is no picture.
    """
    if not src.exists():
        sys.exit(f"image not found: {src}")
    rel = plant_image_path(slug)
    dest = DATA / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(POUCH_IMAGE), str(src), str(dest)]
    if crop:
        cmd += ["--box", crop]
    if snap:
        cmd.append("--snap")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        sys.exit(f"{POUCH_IMAGE} not found or not executable")
    if proc.returncode == 3:
        return None
    if proc.returncode:
        sys.exit(proc.stderr.strip() or f"pouch-image failed ({proc.returncode})")
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)
    return rel


def resolve_crop(spec: str | None, page: OcrPage | None) -> tuple[str | None, bool]:
    """A --crop value -> (box for pouch-image, or None for the whole photo; whether to snap).

    auto (default): the text-free band from OCR, snapped to the picture. none: whole photo.
    Anything else is a manual X,Y,W,H box, used as given.
    """
    if spec == "none":
        return None, False
    if spec in (None, "auto"):
        box = picture_box(page) if page else None
        return box, box is not None
    return spec, False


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


def _check_plant_fields(slug: str, rec: dict) -> list[str]:
    """Checks for qty, growing, image and ocr_text (see CONTRACT.md)."""
    errs = []
    qty = rec.get("qty")
    if qty is not None and (isinstance(qty, bool) or not isinstance(qty, int) or qty < 0):
        errs.append(f"{slug}: qty must be a whole number >= 0")
    if "growing" in rec and not isinstance(rec["growing"], str):
        errs.append(f"{slug}: growing must be a string")
    img = rec.get("image")
    if img is not None:
        if not isinstance(img, str) or Path(img).is_absolute() or ".." in Path(img).parts:
            errs.append(f"{slug}: image must be a relative path inside data/")
        elif not (DATA / img).is_file():
            errs.append(f"{slug}: image not found: {img}")
    ocr = rec.get("ocr_text")
    if ocr is not None and not (isinstance(ocr, list) and all(isinstance(s, str) for s in ocr)):
        errs.append(f"{slug}: ocr_text must be a list of strings")
    return errs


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


_SINGLE_POUCH_FLAGS = ("name", "slug", "image")


def cmd_pouch_ingest(a: argparse.Namespace) -> None:
    """Ingest front/back pouch photos: OCR, parse with a layout, archive the picture."""
    image_paths = [Path(p) for p in a.images]
    if a.pair_size < 1:
        sys.exit("--pair-size must be >= 1")
    groups = [image_paths[i:i + a.pair_size] for i in range(0, len(image_paths), a.pair_size)]
    used = [f"--{f}" for f in _SINGLE_POUCH_FLAGS if getattr(a, f)]
    if a.crop not in (None, "auto", "none"):
        used.append("--crop X,Y,W,H")
    if used and len(groups) > 1:
        sys.exit(f"{', '.join(used)}: only for a single pouch (got {len(groups)})")
    extra = [Path(a.image)] if a.image else []
    for p in image_paths + extra:
        if not p.exists():
            sys.exit(f"image not found: {p}")

    pages = run_ocr(image_paths + extra, quiet=a.quiet)
    existing = load_plants()
    rows = []
    for idx, group in enumerate(groups, start=1):
        if not a.quiet:
            print(f"[{idx}/{len(groups)}] {', '.join(p.name for p in group)}", file=sys.stderr)
        front = pick_front(group, pages)
        ordered = [front] + [p for p in group if p != front]
        group_lines = [ln for img in ordered for ln in pages[img].lines]
        texts = [ln.text for ln in group_lines]
        layout = a.layout or pick_layout(texts)
        title, article = front_name(pages[front], layout)
        parsed = parse_pouch_lines(texts, layout=layout, title=title)
        if article and LAYOUT_PROFILES[layout].get("supplier"):
            parsed.setdefault("source", f"{LAYOUT_PROFILES[layout]['supplier']} {article}")
        checks = []
        unsure = sum(ln.confidence < LOW_CONFIDENCE for ln in group_lines)
        if unsure:
            checks.append(f"{unsure}/{len(group_lines)} unsure")
        name = a.name or parsed.get("name") or front.stem
        slug = slugify(a.slug or name)
        if not slug or not re.fullmatch(r"[a-z0-9-]+", slug):
            sys.exit(f"invalid slug derived from {name!r}")

        record = dict(existing.get(slug, {}))
        if a.name or a.overwrite or "name" not in record:
            record["name"] = name
        for k, v in parsed.items():
            if k != "name" and (k not in record or a.overwrite):
                record[k] = v
        if a.supplier:
            record["supplier"] = a.supplier
        if a.source:
            record["source"] = a.source

        if not a.no_image:
            src = Path(a.image) if a.image else front
            crop, snap = resolve_crop(a.crop, pages[src])
            if crop is None and a.crop != "none":
                checks.append("whole photo")
            if a.dry_run:
                record["image"] = plant_image_path(slug)
            else:
                rel = archive_plant_image(src, slug, crop=crop, snap=snap)
                if rel:
                    record["image"] = rel
                else:
                    checks.append("no picture")
        if not a.dry_run:
            PLANTS.mkdir(parents=True, exist_ok=True)
            write_toml(PLANTS / f"{slug}.toml", record)
        existing[slug] = record
        rows.append({"slug": slug, "name": record["name"], "image": record.get("image", "-"),
                     "check": "; ".join(checks)})

    table(rows, ["slug", "name", "image", "check"])
    if a.dry_run:
        print("dry run: nothing written", file=sys.stderr)


def cmd_crop(a: argparse.Namespace) -> None:
    """Crop and archive a picture for an existing plant (default: found from OCR, snapped)."""
    need_plant(a.slug)
    src = Path(a.image)
    if not src.exists():
        sys.exit(f"image not found: {src}")
    page = run_ocr([src], quiet=True)[src] if a.crop in (None, "auto") else None
    crop, snap = resolve_crop(a.crop, page)
    if crop is None and a.crop != "none":
        print("no text-free band found; using the whole photo", file=sys.stderr)
    if a.dry_run:
        rel = plant_image_path(a.slug)
    else:
        rel = archive_plant_image(src, a.slug, crop=crop, snap=snap)
        if rel is None:
            sys.exit(f"{a.slug}: no picture found in {src}; try --crop none or --crop X,Y,W,H")
        record = load_plants()[a.slug]
        record["image"] = rel
        write_toml(PLANTS / f"{a.slug}.toml", record)
    print(f"{a.slug}: image -> {rel}" + (f" (box {crop})" if crop else "") + (" (dry run)" if a.dry_run else ""))


# ---------- argument parsing -------------------------------------------------
def _add_picture_args(p: argparse.ArgumentParser) -> None:
    """--crop, shared by `pouch ingest` and `crop`."""
    p.add_argument("--crop", help="picture: auto (default; found from OCR text positions and trimmed to "
                                  "its edges), none (whole photo), or X,Y,W,H (0-1 fractions or whole pixels)")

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
    p_pouch_ing.add_argument("--layout", choices=sorted(LAYOUT_PROFILES),
                             help="pouch layout (default: detected from the supplier named on the pouch)")
    p_pouch_ing.add_argument("--name", help="override detected plant name (single pouch)")
    p_pouch_ing.add_argument("--slug", help="override plant slug (single pouch)")
    p_pouch_ing.add_argument("--supplier", help="override supplier")
    p_pouch_ing.add_argument("--source", help="source note (e.g. 'pouch batch 2026-12')")
    p_pouch_ing.add_argument("--image", help="image to archive instead of the front (single pouch)")
    _add_picture_args(p_pouch_ing)
    p_pouch_ing.add_argument("--no-image", action="store_true", help="skip archiving picture")
    p_pouch_ing.add_argument("--overwrite", action="store_true", help="overwrite existing fields on existing plant")
    p_pouch_ing.add_argument("--dry-run", action="store_true", help="parse and preview without writing files")
    p_pouch_ing.add_argument("--quiet", action="store_true", help="suppress progress output on stderr")
    p_pouch_ing.set_defaults(func=cmd_pouch_ingest)

    p_crop = sub.add_parser("crop", help="crop and archive a picture for a plant")
    p_crop.add_argument("slug", help="existing plant slug")
    p_crop.add_argument("image", help="source image path")
    _add_picture_args(p_crop)
    p_crop.add_argument("--dry-run", action="store_true", help="preview without writing files")
    p_crop.set_defaults(func=cmd_crop)

    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()
