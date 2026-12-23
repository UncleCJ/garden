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
import base64
import copy
import csv
import datetime as dt
import difflib
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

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
    "name", "latin", "kind", "supplier", "source", "article", "colors", "cut_flower",
    "sow_indoor", "sow_outdoor", "harvest", "sun", "height_cm",
    "sow_depth_cm", "spacing_cm", "germination_days", "notes",
    "qty", "growing", "image", "image_credit", "links", "ocr_text",
]

SUN = ("full", "partial", "shade")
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
# A layout is what a supplier prints the same way on every pouch. Impecta fronts list the
# article number, badges (sideways, so OCR reads 'FÖRKULTIVERA' as 'PORKULTVER'), then the
# name and 'Cultivar'. Impecta backs come in two kinds: labelled ('Såtid: feb-sep',
# 'Höjd: 15 cm') and an icon grid (height first; months are coloured bars that OCR cannot
# read, so months come only from labels).
#
# The other suppliers print several languages, Swedish first. A profile says how to find the
# supplier ('match', folded substrings; default the supplier's name), the name ('name' rule,
# see front_name), whether a 3-5 digit article number is printed ('article'), and the icon
# row: 'icons' is the order of its values, read left to right on the back ('icon_read': 'x'),
# or as Impecta's text order ('text'). Without 'icons' the icon row is not read: a value in
# the wrong field is worse than none. 'roman' names Roman-numeral month ranges in order.
LAYOUT_PROFILES: dict[str, dict] = {
    "generic": {"supplier": None, "name": "tallest"},
    "impecta": {"supplier": "Impecta", "name": "first", "article": True,
                "icons": ("height", "depth", "spacing", "days"), "icon_read": "text"},
    "nelson": {"supplier": "Nelson Garden", "match": ("nelson garden", "nelsongarden"),
               "name": "marked", "article": True,
               "icons": ("depth", "spacing", "row"), "icon_read": "x"},
    "agronom": {"supplier": "Agronom", "match": ("agronom", "tested in the garde", "seklos"),
                "name": "dotted",
                "icons": ("depth", "spacing", "height"), "icon_read": "x",
                "roman": ("sow", "plant_out", "harvest")},
    "weibulls": {"supplier": "Weibulls", "name": "heading", "article": True,
                 "icons": ("spacing", "row", "depth"), "icon_read": "x"},
    "blomsterlandet": {"supplier": "Blomsterlandet", "name": "quoted"},   # a plant tag, not seeds
}

# Printed matter that is not about the plant, matched as substrings of folded lines. A whole
# line also matches if it is close to one (OCR misreadings: 'Direktsadd', 'Förkultivenng').
_BOILERPLATE = (
    "impecta", "fröhandel", "handel", "frökällan", "batch", "sista förs", "förkultivering",
    "förkultivera", "direktsådd", "månad", "såtid", "blomtid", "skördetid", "växtläge",
    "härdighet", "odling", "grobarhet", "eu-kvalitet", "eu:s regler", "fsc", "mer information",
    "plant passport", "växtpass", "weibulls", "nelson", "agronom", "tested in the garden",
    "augalo pasas",
)
_BADGES = ("eko", "ekologisk", "krav", "f1", "nyhet", "fro")
# Prose never contains these; they end a description or cultivation paragraph.
_PROSE_STOP = ("impecta", "batch", "sista förs", "grobarhet", "eu-kvalitet", "eu:s regler", "fsc", "|")

_KIND_HINTS = {   # matched in the plant's base name; anything else is a flower
    "vegetable": ("tomat", "gurka", "paprika", "böna", "bönor", "ärt", "lök", "kål", "mangold",
                  "morot", "sallat", "rädisa", "rödbeta", "pumpa", "squash", "spenat"),
    "fruit": ("blåbär", "hallon", "jordgubb", "vinbär", "krusbär", "björnbär", "äpple", "päron",
              "plommon"),
    "herb": ("persilja", "koriander", "dragon", "dill", "basilika", "timjan", "oregano",
             "rosmarin", "salvia", "mynta", "gräslök"),
}
_MONTH_WORDS = {
    "jan": 1, "januari": 1, "feb": 2, "februari": 2, "mar": 3, "mars": 3, "apr": 4, "april": 4,
    "maj": 5, "jun": 6, "juni": 6, "jul": 7, "juli": 7, "aug": 8, "augusti": 8,
    "sep": 9, "sept": 9, "september": 9, "okt": 10, "oktober": 10, "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_HARVEST_LABELS = ("blomtid", "skordas", "skordetid", "blomtid/skord", "mognadstid")   # folded
_SUN_LABELS = ("vaxtlage", "lage")
_LABELLED = re.compile(r"[•>.\s]*([^\W\d][\w/ ]{1,20}?)(?:, ?cm)?\s*:\s*(.*)")
_SEEDS = re.compile(r"(\d+) ?(?:fr\w|p\w?llets)")
_RANGE = re.compile(r"(\d+(?:[.,]\d+)?)(?:\s*-\s*(\d+(?:[.,]\d+)?))?\s*(cm|dagar)\.?")
# Labelled sowing facts (folded label -> field); grid backs print them as an icon row instead.
_SOW_FACTS = {"sadjup": "sow_depth_cm", "plantavstand": "spacing_cm", "grotid": "germination_days"}
# A binomial, maybe a hybrid ('Petunia x hybrida') or followed by its cultivar; 'A ' = plant passport.
# Its author may follow ('Helianthus annuus L.').
_LATIN = re.compile(r"(?:[A-D] )?([A-Z][a-z]+ (?:[x×] )?[a-z]{3,}(?: [a-z]{3,})?)"
                    r"(?: ['’‘][^'’‘]+['’‘]| [A-Z][a-z]*\.)?")
# In capitals, a hybrid or with its author, so a name like 'SOLROS HENRY WILDE' is not taken:
# 'PETUNIA X HYBRIDA VILM.', 'HELIANTHUS ANNUUS L.'
_LATIN_CAPS = re.compile(r"([A-Z]{3,}) (?:[X×] ([A-Z]{3,})(?: [A-Z]+\.?)?|([A-Z]{3,}) [A-Z]+\.)")
# Where cultivation text starts: 'Odling:' (Impecta, Weibulls, mid-line) or 'Direktsådd:' (Nelson).
_PROSE_START = re.compile(r"(?i)(?:^|(?<=[.!?])\s+)-?(odling|direkts[åa]dd)\s*:")
_GERMINATION = re.compile(r"(?i)\bgror (?:på |efter |inom )?(\d+)(?:\s*-\s*(\d+))? dagar")
_ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9,
          "X": 10, "XI": 11, "XII": 12}
# An icon value alone on a line: '1 cm', '10-15 cm', '20-50 CM', '5-15 dagar' (OCR may read
# 'cm' with Cyrillic letters).
_ICON_VALUE = re.compile(r"(?i)[.\s]*(\d+(?:[.,]\d+)?)(?:\s*-\s*(\d+(?:[.,]\d+)?))?\s*([cс][mм]|dagar)\.?")
_SWEDISH_EXTRA = set("åäöÅÄÖéÉüÜ")


def _fold(text: str) -> str:
    """Lowercase without accents, for matching OCR text: 'Såtid', 'Sâtid', 'Satid' -> 'satid'."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


_BOILERPLATE_F = tuple(_fold(s) for s in _BOILERPLATE)


# The round badge 'BRA FÖR BIN' (och insekter), read curved: 'Gat FOR BIA', 'Dan FOR Di', 'SAT FOR 8I4'.
_BEE_BADGE = re.compile(r"\w{3} for \w{2,3}")


def _is_label(folded: str) -> bool:
    """Pouch boilerplate rather than a name, allowing for OCR misreadings."""
    return (any(s in folded for s in _BOILERPLATE_F)
            or bool(_BEE_BADGE.fullmatch(folded))
            or bool(difflib.get_close_matches(folded, _BOILERPLATE_F, n=1, cutoff=0.8)))


_CYRILLIC = str.maketrans("АВСЕНКМОРТХаеорсхуı", "ABCEHKMOPTXaeopcxyi")   # look-alikes OCR mixes in, and dotless i


def _plain_letters(text: str) -> str:
    """Drop accents Swedish names do not use, which OCR adds ('Feuriơ' -> 'Feurio'), and read
    Cyrillic look-alikes as Latin ('ТОМАT' -> 'TOMAT')."""
    text = text.translate(_CYRILLIC)
    return "".join(c if c in _SWEDISH_EXTRA else unicodedata.normalize("NFKD", c)[0] for c in text)


def _fix_case(text: str) -> str:
    """'LeJongap' -> 'Lejongap'; all-caps words like 'EKO' or 'F1' are left alone."""
    return " ".join(
        w[0] + w[1:].lower() if w[1:] != w[1:].lower() and w != w.upper() else w
        for w in text.split()
    )


def _clean_name(text: str) -> str:
    return _fix_case(_plain_letters(re.sub(r"\s+", " ", text.strip("•-*·'\"‘’ "))))


def _name_like(text: str) -> bool:
    """A plant name: a few mixed-case words; not a sentence, badge, number, cultivar or boilerplate.

    All-caps lines are badges on Impecta pouches (and read sideways, so garbled).
    """
    text = text.strip()
    letters = [c for c in text if c.isalpha()]
    folded = _fold(text.strip(" .!•>"))
    return (len(letters) >= 3 and not all(c.isupper() for c in letters)
            and text[:1] not in "'’‘(" and len(text.split()) <= 4
            and not re.search(r"[.,:;]\s|[.:;]$|\d", text)
            and folded not in _BADGES and not _is_label(folded))


def title_line(page: OcrPage) -> str | None:
    """The tallest name-like text on a pouch front; usually the plant name."""
    candidates = [ln for ln in page.lines if _name_like(ln.text)]
    return _clean_name(max(candidates, key=lambda ln: ln.box[3]).text) if candidates else None


def pick_front(group: list[Path], pages: dict[Path, OcrPage]) -> Path:
    """The front: the photo with the fewest lines of text (the back carries the instructions)."""
    return min(group, key=lambda p: len(pages[p].lines))


def pick_layout(lines: list[str]) -> str:
    """The layout whose supplier is named in the text, else 'generic'."""
    text = _fold(" ".join(lines))
    for name, prof in LAYOUT_PROFILES.items():
        if any(_fold(m) in text for m in prof.get("match", [prof["supplier"]] if prof["supplier"] else [])):
            return name
    return "generic"


def _sentence_case(text: str) -> str:
    """'AMERIKANSKT BLÅBÄR' -> 'Amerikanskt blåbär'; mixed case is left alone."""
    letters = [c for c in text if c.isalpha()]
    return text[:1] + text[1:].lower() if letters and all(c.isupper() for c in letters) else text


def _uninvert(text: str) -> str:
    """A catalogue name written base first: 'Sallat, Vinter-/Mâche-' -> 'Vintersallat'."""
    m = re.fullmatch(r"(\w+), (\w+)-(?:/.*)?", text.strip())
    return m.group(2) + m.group(1).lower() if m else text


def _name_by_rule(rule: str, page: OcrPage, lines: list[str]) -> str | None:
    """The plant's name on a pouch front, by a layout's rule:

    tallest      the tallest name-like text
    first        the first name-like line (Impecta)
    marked       the line marked 'SE ' among the languages, uninverted (Nelson Garden)
    first_text   the first line of words that is not boilerplate, commas allowed
    heading      the back's first heading in capitals followed by '(ettårig)', else first_text (Weibulls)
    quoted       the words before a quoted cultivar, not Latin (Blomsterlandet)
    dotted       the first of the names in 'SOLROS • SOLSIKKE' on the front, and the cultivar in
                 capitals on the line before it; else above_title (Agronom)
    above_title  the front's title is the cultivar; the name is the line above it on the back
    """
    texts = [ln.text.strip() for ln in page.lines]
    if rule == "first":
        return next((t for t in texts if _name_like(t)), None)
    if rule == "marked":
        return next((_uninvert(t[3:]) for t in texts if re.match(r"(?i)se ", t)), None)
    if rule == "heading":
        for t in lines[len(texts):]:
            m = re.fullmatch(r"([^()a-z]*[A-ZÅÄÖ][^()]*?)\s*\([^()]+\)", t.strip())
            if m and sum(c.isupper() for c in m.group(1)) >= 0.8 * sum(c.isalpha() for c in m.group(1)):
                return m.group(1)[:1] + m.group(1)[1:].lower()
        rule = "first_text"
    if rule == "first_text":
        return next((t.rstrip(", ") for t in texts if sum(c.isalpha() for c in t) >= 3
                     and not re.search(r"\d", t) and not _is_label(_fold(t))), None)
    if rule == "dotted":
        i = next((i for i, t in enumerate(texts) if "•" in t.strip("• ")), None)
        if i is not None:
            base = _sentence_case(_plain_letters(texts[i].split("•")[0].strip()))
            before = texts[i - 1] if i else ""
            caps = before.isupper() and not _is_label(_fold(before)) and not re.search(r"\d", before)
            return f"{base} - {before.title()}" if caps else base
        rule = "above_title"
    if rule == "quoted":
        for t in lines:
            m = re.fullmatch(r"(.+?) ['’‘][^'’‘]+['’‘]", t.strip())
            if m and not _latin_of(t):
                return _sentence_case(m.group(1))
        return None
    title = title_line(page)
    if rule == "above_title" and title:
        back = lines[len(texts):]
        i = next((i for i, t in enumerate(back) if _fold(t).strip(" *.") == _fold(title)), 0)
        return f"{_sentence_case(back[i - 1].strip())} - {title}" if i else title
    return title


def front_name(page: OcrPage, layout: str, lines: list[str] | None = None) -> tuple[str | None, str | None]:
    """(name, article number) from a pouch front, by the layout's name rule.

    `lines` is all the pouch's text, front first (needed by the 'quoted' and 'above_title'
    rules). The article number is the first line of 3-5 digits, read only where the layout
    says the supplier prints one.
    """
    profile = LAYOUT_PROFILES.get(layout, LAYOUT_PROFILES["generic"])
    name = _name_by_rule(profile["name"], page, lines or [ln.text for ln in page.lines])
    texts = [ln.text.strip() for ln in page.lines]
    article = next((t for t in texts if re.fullmatch(r"\d{3,5}", t)), None) if profile.get("article") else None
    return (_clean_name(name) if name else None), article


def _label_pairs(lines: list[str]) -> list[tuple[str, str, list[int]]]:
    """(folded label, value, line indices) for each label on the pouch.

    Usually 'Label: value' on one line. Labels printed as a column, with their values in a
    column after them, come as a run of empty labels ('Sátid:', 'Sådjup:') followed by their
    values ('april-juni', '1 cm'); they are paired in order with the unlabelled lines that
    follow the run, as many as there are labels. One empty label takes the next line
    ('Höjd, cm:' then '60').
    """
    out = []
    i = 0
    while i < len(lines):
        m = _LABELLED.fullmatch(lines[i].strip())
        if not m:
            i += 1
        elif m.group(2).strip():
            out.append((_fold(m.group(1)).strip(), m.group(2).strip(), [i]))
            i += 1
        else:
            run = []
            while i < len(lines) and (m := _LABELLED.fullmatch(lines[i].strip())) and not m.group(2).strip():
                run.append((_fold(m.group(1)).strip(), i))
                i += 1
            values = []
            while len(values) < len(run) and i < len(lines) and not _LABELLED.fullmatch(lines[i].strip()):
                values.append(i)
                i += 1
            out += [(key, lines[v].strip(), [k, v]) for (key, k), v in zip(run, values)]
    return out


def _labelled(lines: list[str]) -> dict[str, str]:
    """{folded label: value}; the first of each label wins."""
    out: dict[str, str] = {}
    for key, value, _ in _label_pairs(lines):
        out.setdefault(key, value)
    return out


def _months_in(text: str) -> list[int]:
    """Months named in a label's value: 'feb-mars/jan-dec' -> 1-12, 'juli-sep' -> [7, 8, 9]."""
    found: list[int] = []
    for part in re.split(r"[/,]", _fold(text)):
        ms = [_MONTH_WORDS[w] for w in re.findall(r"[a-z]+", part) if w in _MONTH_WORDS]
        if len(ms) == 2 and "-" in part:
            a, b = ms
            found += range(a, b + 1) if a <= b else [*range(a, 13), *range(1, b + 1)]
        else:
            found += ms
    return sorted(set(found))


def _icon_cms(lines: list[str]) -> list[int | None]:
    """Line numbers of an Impecta icon row's cm values: [height, depth, spacing], a missing one None.

    Some pouches leave the height blank, so two values are depth and spacing. Fewer say nothing.
    """
    cms = [i for i, ln in enumerate(lines) if (m := _RANGE.fullmatch(ln.strip())) and m.group(3) == "cm"]
    return [*cms[:3]] if len(cms) >= 3 else [None, *cms] if len(cms) == 2 else [None] * 3


def _height(lines: list[str], labels: dict[str, str], icons_in_text: bool = True) -> int | None:
    """'Höjd: 80 cm' if labelled ('Höjd: -' = unknown), else, where the layout's icon row is read
    in text order, its first value, the top of a range ('40-60 cm')."""
    if "hojd" in labels:
        m = re.search(r"\d{2,3}", labels["hojd"])
        return int(m.group()) if m else None
    i = _icon_cms(lines)[0] if icons_in_text else None
    return int(_range(lines[i], "cm")[-1]) if i is not None else None


def _qty(lines: list[str], labels: dict[str, str]) -> int | None:
    """Seeds in the pouch: 'Portion: 150 frö', or a line that is just '300 frö' / '20 pellets'."""
    m = re.search(r"\d+", labels.get("portion", ""))
    if m:
        return int(m.group())
    for line in lines:
        m = _SEEDS.fullmatch(line.strip())
        if m:
            return int(m.group(1))
    return None


def _range(text: str, unit: str) -> list[float | int]:
    """'1-2 cm' -> [1, 2], '0,5 cm' -> [0.5], '10-30 dagar' -> [10, 30]; [] if no such value."""
    m = _RANGE.search(text)
    if not m or m.group(3) != unit:
        return []
    nums = [float(g.replace(",", ".")) for g in m.group(1, 2) if g]
    return [int(n) if n.is_integer() else n for n in nums]


def _sow_facts(lines: list[str], labels: dict[str, str], icons_in_text: bool = True) -> tuple[dict[str, list], set[int]]:
    """Sowing depth, plant spacing and germination days, and the lines read from an icon row.

    Labelled ('Sådjup: 1-2 cm', 'Plantavstånd: 15 cm', 'Grotid: 10-20 dagar') where the pouch
    has those labels. An Impecta grid back prints an icon row instead, read in text order as
    lines that are only a value: height, depth, spacing in cm, then 'N-M dagar'. Other layouts'
    icon rows are read from the photo (icon_row).
    """
    if any(k in labels for k in _SOW_FACTS):
        return {field: _range(labels.get(key, ""), "dagar" if key == "grotid" else "cm")
                for key, field in _SOW_FACTS.items()}, set()
    if not icons_in_text:
        return {}, set()
    _, depth, spacing = _icon_cms(lines)
    days = next((i for i, ln in enumerate(lines)
                 if (m := _RANGE.fullmatch(ln.strip())) and m.group(3) == "dagar"), None)
    found = {f: [i] if i is not None else []
             for f, i in (("sow_depth_cm", depth), ("spacing_cm", spacing), ("germination_days", days))}
    unit = {"germination_days": "dagar"}
    return ({f: _range(lines[i[0]], unit.get(f, "cm")) if i else [] for f, i in found.items()},
            {i for idx in found.values() for i in idx})


def _germination(text: str) -> list[int]:
    """Germination days from running text: '... gror på 17-20 dagar' -> [17, 20]."""
    m = _GERMINATION.search(text)
    return [int(g) for g in m.groups() if g] if m else []


def _roman_months(lines: list[str], names: tuple[str, ...]) -> tuple[dict[str, list[int]], set[int]]:
    """Month ranges in Roman numerals ('III-IV', 'VI-IX'), named in order; ({}, set()) unless
    there are exactly as many as names."""
    found = [(i, m) for i, ln in enumerate(lines)
             if (m := re.fullmatch(r"\s*([IVX]+)\s*-\s*([IVX]+)\s*", ln.upper()))
             and m.group(1) in _ROMAN and m.group(2) in _ROMAN]
    if len(found) != len(names):
        return {}, set()
    out = {}
    for name, (_, m) in zip(names, found):
        a, b = _ROMAN[m.group(1)], _ROMAN[m.group(2)]
        out[name] = list(range(a, b + 1)) if a <= b else [*range(a, 13), *range(1, b + 1)]
    return out, {i for i, _ in found}


def _sun(value: str) -> str | None:
    v = _fold(value)
    if "halvskugga" in v:
        return "partial"
    if "skugga" in v:
        return "shade"
    return "full" if "sol" in v else None


def _latin_of(line: str) -> str | None:
    """The binomial a line is: 'Ammi majus', 'A Beta vulgaris' (plant passport),
    "Vaccinium corymbosum 'Spartan'" -> 'Vaccinium corymbosum', 'PETUNIA X HYBRIDA VILM.' ->
    'Petunia × hybrida'."""
    s = line.strip()
    if _is_label(_fold(s)):
        return None
    if m := _LATIN.fullmatch(s):
        return m.group(1).replace(" x ", " × ")
    if m := _LATIN_CAPS.fullmatch(s):
        hybrid = " ×" if m.group(2) else ""
        return f"{m.group(1).capitalize()}{hybrid} {(m.group(2) or m.group(3)).lower()}"
    return None


def _latin(lines: list[str]) -> str | None:
    """The first line that is just a binomial."""
    return next((latin for line in lines if (latin := _latin_of(line))), None)


def _cultivar(lines: list[str]) -> str | None:
    """The first quoted name: "F1 'Super Magic Rose'" -> 'Super Magic Rose'; one printed in
    mixed case is preferred to the same in capitals ('SPARTAN' on a tag's front)."""
    found = [_clean_name(m.group(1)) for line in lines if (m := re.search(r"['’‘]([^'’‘]{2,35})['’‘]", line))]
    if not found:
        return None
    return next((c for c in found if c != c.upper()), found[0].title())


def _kind(base: str | None) -> str | None:
    low = (base or "").lower()
    return next((kind for kind, hints in _KIND_HINTS.items() if any(h in low for h in hints)), None)


def _is_prose(line: str) -> bool:
    """A line of running text: a few words, or a paragraph's short last line ('kokböna.',
    'En delikatess.'); not a heading ('MOROT, TIDIG'), label, number, name ending in a quoted
    cultivar, or boilerplate."""
    s = line.strip()
    m = _LABELLED.fullmatch(s)
    first = (s.split() or [""])[0].strip(",.")
    heading = len(first) >= 4 and first.isalpha() and first.isupper()
    n = len(re.findall(r"[^\W\d_]{2,}", s))
    words = n >= 3 or (s.endswith((".", "!", "?")) and (s[:1].islower() or n >= 2))
    return (words and not heading and not re.match(r"['’‘(]", s)
            and not re.search(r"['’‘][^'’‘]{2,35}['’‘]$", s)
            and not (m and _fold(m.group(1)) != "odling" and len(m.group(1)) < 25)
            and not any(w in _fold(s) for w in _PROSE_STOP))


def _join_prose(lines: list[str]) -> str:
    """Join lines, mending words hyphenated across a line break ('kruk-' + 'växt' -> 'krukväxt')."""
    out = ""
    for ln in (ln.strip() for ln in lines):
        out = out[:-1] + ln if out.endswith("-") and ln[:1].islower() else f"{out} {ln}".strip()
    return re.sub(r"\s+", " ", out)


def _prose_span(lines: list[str]) -> tuple[int, int, int | None, int] | None:
    """(first, start, cut, end): notes are lines[first:start] and lines[start][:cut]; growing is
    lines[start][cut:] (from 'Odling:' or 'Direktsådd:', which may start mid-line) and
    lines[start + 1:end]. Without such a label, the first paragraph of two lines or more is the
    notes and cut is None. Multilingual pouches print Swedish first, so the first match is Swedish."""
    hit = next(((i, m) for i, ln in enumerate(lines) if (m := _PROSE_START.search(ln))), None)
    if hit is None:
        i = 0
        while i < len(lines):
            j = i
            while j < len(lines) and _is_prose(lines[j]):
                j += 1
            if j - i >= 2:
                return i, j, None, j
            i = j + 1
        return None
    start, m = hit
    first = start
    while first > 0 and _is_prose(lines[first - 1]):
        first -= 1
    end = start + 1
    while end < len(lines) and _is_prose(lines[end]):
        end += 1
    return first, start, m.start(1), end


def _prose_blocks(lines: list[str]) -> tuple[str | None, str | None]:
    """(notes, growing): the description, and the cultivation text from 'Odling:' (label dropped)
    or 'Direktsådd:' (label kept)."""
    span = _prose_span(lines)
    if span is None:
        return None, None
    first, start, cut, end = span
    if cut is None:
        return _join_prose(lines[first:start]) or None, None
    head, tail = lines[start][:cut], re.sub(r"(?i)^\s*-?odling\s*:\s*", "", lines[start][cut:])
    growing = _join_prose([tail, *lines[start + 1:end]])
    return _join_prose([*lines[first:start], head.rstrip(" -")]) or None, growing or None


def _sow_field(growing: str | None) -> str:
    """Where a pouch's sowing months go: indoors if the cultivation text's first way to sow is
    'Förkultiveras' or 'Sås inomhus', not 'Sås direkt'."""
    m = re.search(r"forkultiveras|s[ao]s (?:inomhus|direkt)", _fold(growing or ""))
    return "sow_indoor" if m and "direkt" not in m.group() else "sow_outdoor"


def parse_pouch_lines(lines: list[str], layout: str = "generic", title: str | None = None) -> dict:
    """Plant fields from a pouch's OCR lines (front first); `title` (from front_name) is the base name.

    Months are read from labels ('Såtid: feb-mars', 'Blomtid: juli-sep'), else from Roman
    numerals where the layout names them. Sowing goes to sow_indoor if the cultivation text
    first says 'Förkultiveras' or 'Sås inomhus', or the months include planting out, else to
    sow_outdoor.
    """
    profile = LAYOUT_PROFILES.get(layout, LAYOUT_PROFILES["generic"])
    labels = _labelled(lines)
    notes, growing = _prose_blocks(lines)
    base = title or next((_clean_name(t) for t in lines if _name_like(t)), None)
    cultivar = _cultivar(lines)
    sow = _sow_field(growing)
    sow_months = _months_in(labels.get("satid", ""))
    harvest = _months_in(next((labels[k] for k in _HARVEST_LABELS if k in labels), ""))
    in_text = profile.get("icon_read") == "text"
    facts, used = _sow_facts(lines, labels, in_text)
    if not facts.get("germination_days"):
        facts["germination_days"] = _germination(f"{notes or ''} {growing or ''}")
    if not (sow_months or harvest) and profile.get("roman"):
        roman, roman_used = _roman_months(lines, profile["roman"])
        sow = "sow_indoor" if "plant_out" in roman else sow
        sow_months, harvest, used = roman.get("sow", []), roman.get("harvest", []), used | roman_used

    data = {
        "name": f"{base} - {cultivar}" if base and cultivar and _fold(cultivar) not in _fold(base)
                else base or cultivar,
        "latin": _latin(lines),
        "kind": _kind(base),
        "supplier": profile["supplier"],
        sow: sow_months,
        "harvest": harvest,
        "sun": _sun(next((labels[k] for k in _SUN_LABELS if k in labels), "")),
        "height_cm": _height(lines, labels, in_text),
        **facts,
        "qty": _qty(lines, labels),
        "notes": notes,
        "growing": growing,
    }
    data = {k: v for k, v in data.items() if v not in (None, "", [])}
    data["ocr_text"] = _leftover(lines, data, used)
    return data if data["ocr_text"] else {k: v for k, v in data.items() if k != "ocr_text"}


def _leftover(lines: list[str], data: dict, used: set[int]) -> list[str]:
    """The OCR lines no field was read from (`used` already holds some), once each, kept for reference."""
    used = set(used)
    span = _prose_span(lines)
    if span and ("notes" in data or "growing" in data):
        used.update(range(span[0], span[3]))
    base = data.get("name", "").split(" - ")[0]
    field_labels = {"satid", "hojd", "portion", *_SUN_LABELS, *_SOW_FACTS, *_HARVEST_LABELS}
    for key, _, idx in _label_pairs(lines):
        if key in field_labels:
            used.update(idx)
    for i, line in enumerate(lines):
        s = line.strip()
        if ((base and _clean_name(s) == base)
                or re.search(r"['’‘][^'’‘]{2,35}['’‘]", s)
                or (_latin_of(s) and _latin_of(s) == data.get("latin"))
                or s == f"{data.get('height_cm')} cm"
                or ((q := _SEEDS.fullmatch(s)) and int(q.group(1)) == data.get("qty"))):
            used.add(i)
    return list(dict.fromkeys(s for i, ln in enumerate(lines) if i not in used and (s := ln.strip())))


# ---------- pouch: images -----------------------------------------------------
def plant_image_path(slug: str) -> str:
    """Where a plant's picture lives, relative to DATA."""
    return f"{MEDIA_DIR_NAME}/{slug}.jpg"


def archive_plant_image(src: Path, slug: str) -> str:
    """Write the whole photo as an upright JPEG to DATA/plant_image_path(slug) and return that path."""
    if not src.exists():
        sys.exit(f"image not found: {src}")
    rel = plant_image_path(slug)
    dest = DATA / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(POUCH_IMAGE), str(src), str(dest)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        sys.exit(f"{POUCH_IMAGE} not found or not executable")
    if proc.returncode:
        sys.exit(proc.stderr.strip() or f"pouch-image failed ({proc.returncode})")
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)
    return rel


def sample_brightness(path: Path, points: list[tuple[float, float]]) -> list[float]:
    """Brightness (0-1) around each point (X,Y as 0-1 fractions of the upright photo), via pouch-image."""
    spec = " ".join(f"{min(max(x, 0), 1):.4f},{min(max(y, 0), 1):.4f}" for x, y in points)
    try:
        proc = subprocess.run([str(POUCH_IMAGE), str(path), "--sample", spec], capture_output=True, text=True)
    except FileNotFoundError:
        sys.exit(f"{POUCH_IMAGE} not found or not executable")
    if proc.returncode:
        sys.exit(proc.stderr.strip() or f"pouch-image failed ({proc.returncode})")
    return [float(v) for v in proc.stdout.split()]


# ---------- pouch: month grid ------------------------------------------------
# Icon-grid backs print months as a table: a 'Månad' header row numbered 1-12, then rows
# 'Såtid' and 'Blomtid' or 'Skördetid' whose filled (dark) cells are the months. OCR places
# the rows and enough month numbers to fit all twelve columns; pouch-image reads the cells.
GRID_ROWS = {"satid": "sow", "blomtid": "harvest", "skordetid": "harvest"}   # folded row labels
FILLED = 0.7   # a cell darker than this share of the row's paper is filled


def _centre(ln: OcrLine) -> tuple[float, float]:
    return ln.box[0] + ln.box[2] / 2, ln.box[1] + ln.box[3] / 2


def _split_months(digits: str) -> list[int]:
    """Consecutive months OCR ran together: '9101112' -> [9, 10, 11, 12], '456' -> [4, 5, 6]."""
    for first in (2, 1):
        month, text, seq = int(digits[:first]), "", []
        while 1 <= month <= 12 and len(text) < len(digits):
            text, seq, month = text + str(month), [*seq, month], month + 1
        if text == digits:
            return seq
    return []


def _fit(pts: list[tuple[float, float]]) -> tuple[float, float]:
    """(intercept, slope) of the least-squares line through (a, b) points."""
    ma, mb = sum(a for a, _ in pts) / len(pts), sum(b for _, b in pts) / len(pts)
    slope = sum((a - ma) * (b - mb) for a, b in pts) / sum((a - ma) ** 2 for a, _ in pts)
    return mb - slope * ma, slope


def _header_numbers(page: OcrPage, header: OcrLine) -> list[OcrLine]:
    hy = _centre(header)[1]
    return [ln for ln in page.lines
            if abs(_centre(ln)[1] - hy) <= header.box[3] and re.fullmatch(r"[\d |]+", ln.text.strip())]


def _month_columns(numbers: list[OcrLine]) -> dict[int, float] | None:
    """x centre of each month column: a straight line through the month numbers OCR read.

    A number read alone gives its box's centre. In a run ('3 456', '9101112') a digit's x is
    estimated from its place in the text, which is rougher, so runs are used only when fewer
    than two months stand alone. None if the months used are too few or off the line.
    """
    alone, runs = [], []
    for ln in numbers:
        text = ln.text.strip()
        if re.fullmatch(r"\d+", text) and len(_split_months(text)) == 1:
            alone.append((_split_months(text)[0], _centre(ln)[0]))
            continue
        for m in re.finditer(r"\d+", ln.text):
            months_ = _split_months(m.group())
            per = len(m.group()) / max(1, len(months_))
            runs += [(mo, ln.box[0] + ln.box[2] * (m.start() + per * (k + 0.5)) / len(ln.text))
                     for k, mo in enumerate(months_)]
    pts = alone if len({mo for mo, _ in alone}) >= 2 else alone + runs
    if len({mo for mo, _ in pts}) < 2:
        return None
    x0, step = _fit(pts)
    if step <= 0 or any(abs(x0 + step * mo - x) > step / 2 for mo, x in pts):
        return None
    return {mo: x0 + step * mo for mo in range(1, 13)}


def grid_months(page: OcrPage) -> tuple[dict[str, list[int]], set[str]]:
    """({'sow': [...], 'harvest': [...]}, OCR texts used) from a month grid; ({}, set()) if none."""
    header = next((ln for ln in page.lines if _fold(ln.text.strip()) == "manad"), None)
    if header is None:
        return {}, set()
    numbers = _header_numbers(page, header)
    columns = _month_columns(numbers)
    rows = [(GRID_ROWS[f], ln) for ln in page.lines
            if (f := re.sub(r"[^a-z]", "", _fold(ln.text))) in GRID_ROWS and ":" not in ln.text]
    if columns is None or not rows:
        return {}, set()
    _, tilt = _fit([_centre(ln) for ln in [header, *numbers]])   # rows slope like the header
    points = [(columns[mo], _centre(ln)[1] + tilt * (columns[mo] - _centre(ln)[0]))
              for _, ln in rows for mo in range(1, 13)]
    light = sample_brightness(page.path, points)
    found: dict[str, list[int]] = {}
    for i, (field, _) in enumerate(rows):
        cells = light[12 * i:12 * i + 12]
        paper = sorted(cells)[-3]
        found.setdefault(field, []).extend(mo for mo, v in enumerate(cells, start=1) if v < FILLED * paper)
    used = {ln.text.strip() for ln in [header, *numbers, *(ln for _, ln in rows)]}
    return {k: sorted(set(v)) for k, v in found.items() if v}, used


# ---------- links: public pages about a plant --------------------------------
# Found over the network, printed for review, written with --write. Swedish Wikipedia by
# Latin name (its redirects map 'Coriandrum sativum' to 'Koriander'), else by the Swedish
# name, which also catches OCR errors in the Latin, else by the genus. Plants of the World
# Online (Kew) by Latin name, through Wikidata's POWO identifiers (property P5037): POWO's
# own API sits behind a bot check. A supplier's product page from its
# sitemap, accepted only if the page shows the plant's article number.
WIKIPEDIA = "https://sv.wikipedia.org"
POWO = "https://powo.science.kew.org/taxon/"
WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"
USER_AGENT = "garden/0.7 (plaintext garden catalogue)"
SUPPLIER_PAGES = {
    "Impecta": {"sitemap": "https://www.impecta.se/sitemap.xml",
                "article": r"/artiklar/(?:zoom/)?{article}[._]"},   # product picture file names
}


def _fetch(url: str) -> str | None:
    """A page's text, or None if it is missing; one retry, as the home connection drops at times."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == 2:
                sys.exit(f"{url}: HTTP {e.code}")
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == 2:
                sys.exit(f"{url}: {e}")
    return None


def _wiki_titles(rec: dict) -> list[str]:
    """Latin name, Swedish name, then the genus: the most specific article that exists wins."""
    latin = rec.get("latin", "")
    return [t for t in (latin, rec.get("name", "").split(" - ")[0], latin.split(" ")[0]) if t]


def wikipedia_links(recs: dict[str, dict]) -> dict[str, str]:
    """{slug: Swedish Wikipedia article} for the Latin name, else the Swedish name, else the genus.

    One API call per 50 titles (Wikipedia rate-limits single lookups); disambiguation pages skipped.
    """
    titles = sorted({t for rec in recs.values() for t in _wiki_titles(rec)})
    renamed: dict[str, str] = {}
    found: set[str] = set()
    for i in range(0, len(titles), 50):
        query = urllib.parse.urlencode({"action": "query", "format": "json", "redirects": 1,
                                        "prop": "pageprops", "ppprop": "disambiguation",
                                        "titles": "|".join(titles[i:i + 50])})
        data = json.loads(_fetch(f"{WIKIPEDIA}/w/api.php?{query}") or "{}").get("query", {})
        renamed |= {r["from"]: r["to"] for r in data.get("normalized", []) + data.get("redirects", [])}
        found |= {p["title"] for p in data.get("pages", {}).values()
                  if "missing" not in p and "disambiguation" not in p.get("pageprops", {})}
    links = {}
    for slug, rec in recs.items():
        for title in _wiki_titles(rec):
            while title in renamed:
                title = renamed[title]
            if title in found:
                links[slug] = f"{WIKIPEDIA}/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
                break
    return links


def powo_links(recs: dict[str, dict]) -> dict[str, str]:
    """{slug: POWO taxon page} for plants whose exact Latin name Wikidata knows; one query."""
    names = {rec["latin"] for rec in recs.values() if rec.get("latin")}
    if not names:
        return {}
    values = " ".join(json.dumps(n) for n in sorted(names))
    query = f"SELECT ?name ?powo WHERE {{ VALUES ?name {{ {values} }} ?item wdt:P225 ?name; wdt:P5037 ?powo. }}"
    url = f"{WIKIDATA_SPARQL}?{urllib.parse.urlencode({'query': query, 'format': 'json'})}"
    rows = json.loads(_fetch(url) or "{}").get("results", {}).get("bindings", [])
    ids = {r["name"]["value"]: r["powo"]["value"] for r in rows}
    return {slug: POWO + ids[rec["latin"]] for slug, rec in recs.items() if rec.get("latin") in ids}


def _sitemap(supplier: str) -> list[str]:
    text = _fetch(SUPPLIER_PAGES[supplier]["sitemap"]) or ""
    return re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", text)


def supplier_link(slug: str, rec: dict, sitemap: list[str]) -> str | None:
    """The supplier's product page: a sitemap URL ending in the slug's words (F1 optional),
    checked for the article number. None without an article number or a confirmed page."""
    pages = SUPPLIER_PAGES.get(rec.get("supplier", ""))
    if not pages or not rec.get("article"):
        return None
    words = set(slug.split("-")) - {"f1"}
    candidates = sorted((u for u in sitemap if words <= set(u.rstrip("/").rsplit("/", 1)[-1].split("-"))),
                        key=len)
    pattern = pages["article"].format(article=re.escape(rec["article"]))
    return next((u for u in candidates[:5] if re.search(pattern, _fetch(u) or "")), None)


def cmd_plant_links(a: argparse.Namespace) -> None:
    """Find Wikipedia, POWO and supplier pages for plants; with --write, add a link for each site
    the plant does not link to yet (an existing, perhaps hand-picked, link is kept)."""
    plants = load_plants()
    for slug in a.slugs:
        need_plant(slug)
    slugs = a.slugs or sorted(plants)
    sitemaps = {s: _sitemap(s) for s in {plants[s].get("supplier") for s in slugs} if s in SUPPLIER_PAGES}
    wiki = wikipedia_links({s: plants[s] for s in slugs})
    powo = powo_links({s: plants[s] for s in slugs})
    rows = []
    for slug in slugs:
        rec = plants[slug]
        found = [wiki.get(slug), supplier_link(slug, rec, sitemaps.get(rec.get("supplier"), [])), powo.get(slug)]
        have = {urllib.parse.urlparse(u).hostname for u in rec.get("links", [])}
        new = [u for u in found if u and urllib.parse.urlparse(u).hostname not in have]   # one per site
        if a.write and new:
            write_toml(PLANTS / f"{slug}.toml", rec | {"links": [*rec.get("links", []), *new]})
        rows.append({"slug": slug, "wikipedia": found[0] or "-",
                     "supplier": found[1].split("://", 1)[-1] if found[1] else "-",
                     "powo": found[2].rsplit(":", 2)[-1] if found[2] else "-", "new": len(new)})
    table(rows, ["slug", "wikipedia", "supplier", "powo", "new"])
    if not a.write:
        print("not written: add --write to save the new links", file=sys.stderr)


# ---------- commands ---------------------------------------------------------
def _span(spec: str | None, flag: str) -> list[float | int]:
    """'1-2' -> [1, 2], '0,5' -> [0.5]; [] when not given."""
    if not spec:
        return []
    nums = _range(f"{spec} cm", "cm")
    if not nums or nums != sorted(nums):
        sys.exit(f"{flag}: expected a number or a range like 1-2, got {spec!r}")
    return nums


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
        "sow_depth_cm": _span(a.depth, "--depth"), "spacing_cm": _span(a.spacing, "--spacing"),
        "germination_days": _span(a.germination, "--germination"), "qty": a.qty, "notes": a.notes, "links": a.link or [],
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
    """Checks for qty, sowing facts, sun, article, growing, image, image_credit, links and ocr_text (see CONTRACT.md)."""
    errs = []
    if "article" in rec and not isinstance(rec["article"], str):
        errs.append(f"{slug}: article must be a string")
    qty = rec.get("qty")
    if qty is not None and (isinstance(qty, bool) or not isinstance(qty, int) or qty < 0):
        errs.append(f"{slug}: qty must be a whole number >= 0")
    for field in ("sow_depth_cm", "spacing_cm", "germination_days"):
        v = rec.get(field)
        if v is not None and not (isinstance(v, list) and 1 <= len(v) <= 2 and v == sorted(v)
                                  and all(isinstance(n, (int, float)) and not isinstance(n, bool)
                                          and n >= 0 for n in v)):
            errs.append(f"{slug}: {field} must be [n] or [low, high], numbers >= 0")
    if rec.get("sun") not in (None, *SUN):
        errs.append(f"{slug}: sun must be one of {', '.join(SUN)}")
    if "growing" in rec and not isinstance(rec["growing"], str):
        errs.append(f"{slug}: growing must be a string")
    img = rec.get("image")
    if img is not None:
        if not isinstance(img, str) or Path(img).is_absolute() or ".." in Path(img).parts:
            errs.append(f"{slug}: image must be a relative path inside data/")
        elif not (DATA / img).is_file():
            errs.append(f"{slug}: image not found: {img}")
    links = rec.get("links")
    if links is not None and not (isinstance(links, list)
                                  and all(isinstance(u, str) and u.startswith("https://") for u in links)):
        errs.append(f"{slug}: links must be a list of https:// URLs")
    if "image_credit" in rec and not isinstance(rec["image_credit"], str):
        errs.append(f"{slug}: image_credit must be a string")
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
        errors += _check_plant_fields(p.stem, d)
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
    errors += check_map()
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


_ICON_FIELDS = {"height": "height_cm", "depth": "sow_depth_cm", "spacing": "spacing_cm",
                "days": "germination_days"}   # 'row' (row spacing) is read but not kept


def icon_row(page: OcrPage, order: tuple[str, ...]) -> tuple[dict, set[str]]:
    """(fields, OCR texts used) from a back's icon row: the lines that are only a value
    ('1 cm', '20-50 CM', '5-15 dagar'), left to right, the same value twice in a row counted
    once (a spacing icon prints it both ways), named by `order`. ({}, set()) unless there are
    exactly as many values as names: OCR missing one would shift the rest into wrong fields.
    Height is a whole number, the top of a range."""
    values = sorted(((ln.box[0], ln.text.strip(), m) for ln in page.lines
                     if (m := _ICON_VALUE.fullmatch(ln.text.strip()))), key=lambda v: v[0])
    values = [v for k, v in enumerate(values) if k == 0 or _fold(v[1]) != _fold(values[k - 1][1])]
    if len(values) != len(order):
        return {}, set()
    out = {}
    for name, (_, _, m) in zip(order, values):
        nums = [float(g.replace(",", ".")) for g in m.group(1, 2) if g]
        nums = [int(n) if n.is_integer() else n for n in nums]
        if name == "height":
            out["height_cm"] = int(nums[-1])
        elif name in _ICON_FIELDS:
            out[_ICON_FIELDS[name]] = nums
    return out, {t for _, t, _ in values}


def read_pouch(group: list[Path], pages: dict[Path, OcrPage], layout: str | None = None) -> tuple[Path, dict]:
    """(front photo, plant fields) for one pouch's photos; fields include 'article' when found.

    Months come from the labels, or else from a month grid on the back (read from the photo).
    """
    front = pick_front(group, pages)
    lines = [ln.text for p in [front, *(p for p in group if p != front)] for ln in pages[p].lines]
    layout = layout or pick_layout(lines)
    title, article = front_name(pages[front], layout, lines)
    fields = parse_pouch_lines(lines, layout=layout, title=title)
    used = set()
    profile = LAYOUT_PROFILES[layout]
    if profile.get("icon_read") == "x":
        for back in (p for p in group if p != front):
            facts, icon_used = icon_row(pages[back], profile["icons"])
            if facts:
                fields = {k: v for k, v in facts.items() if k not in fields} | fields
                used |= icon_used
                break
    if article:
        fields["article"] = article
        used.add(article)
    if not any(k in fields for k in ("sow_indoor", "sow_outdoor", "harvest")):
        for back in (p for p in group if p != front):
            grid, grid_used = grid_months(pages[back])
            if grid:
                fields |= {(_sow_field(fields.get("growing")) if k == "sow" else k): v for k, v in grid.items()}
                used |= grid_used
                break
    leftover = [t for t in fields.pop("ocr_text", []) if t not in used]
    return front, fields | ({"ocr_text": leftover} if leftover else {})


def _pouch_checks(group: list[Path], pages: dict[Path, OcrPage], fields: dict) -> list[str]:
    """What to look at by hand: lines OCR was unsure of, and fields it did not find."""
    lines = [ln for p in group for ln in pages[p].lines]
    checks = []
    unsure = sum(ln.confidence < LOW_CONFIDENCE for ln in lines)
    if unsure:
        checks.append(f"{unsure}/{len(lines)} unsure")
    missing = [k for k in ("latin", "height_cm") if k not in fields]
    if not any(k in fields for k in ("sow_indoor", "sow_outdoor", "harvest")):
        missing.append("months")
    if missing:
        checks.append("no " + ", ".join(missing))
    return checks


def _same_pouch(plants: dict[str, dict], fields: dict) -> str | None:
    """The slug of a plant already ingested from this pouch: same supplier and article number."""
    if "article" not in fields:
        return None
    return next((slug for slug, rec in plants.items()
                 if rec.get("article") == fields["article"] and rec.get("supplier") == fields.get("supplier")),
                None)


def _merge(record: dict, fields: dict, name: str, a: argparse.Namespace) -> dict:
    """Fields into an existing record: kept as they are unless --overwrite names them (or is
    given bare, for all); flags always win."""
    record = dict(record)
    replace = set(PLANT_KEYS) if a.overwrite == "all" else set((a.overwrite or "").split(","))
    if a.name or "name" in replace or "name" not in record:
        record["name"] = name
    for k, v in fields.items():
        if k != "name" and (k not in record or k in replace):
            record[k] = v
    if a.supplier:
        record["supplier"] = a.supplier
    if a.source:
        record["source"] = a.source
    return record


def cmd_pouch_ingest(a: argparse.Namespace) -> None:
    """Ingest front/back pouch photos: OCR, parse with a layout, archive the picture."""
    image_paths = [Path(p) for p in a.images]
    if a.pair_size < 1:
        sys.exit("--pair-size must be >= 1")
    groups = [image_paths[i:i + a.pair_size] for i in range(0, len(image_paths), a.pair_size)]
    used = [f"--{f}" for f in _SINGLE_POUCH_FLAGS if getattr(a, f)]
    if used and len(groups) > 1:
        sys.exit(f"{', '.join(used)}: only for a single pouch (got {len(groups)})")
    extra = [Path(a.image)] if a.image else []
    for p in image_paths + extra:
        if not p.exists():
            sys.exit(f"image not found: {p}")

    pages = run_ocr(image_paths, quiet=a.quiet)
    existing = load_plants()
    rows = []
    for idx, group in enumerate(groups, start=1):
        if not a.quiet:
            print(f"[{idx}/{len(groups)}] {', '.join(p.name for p in group)}", file=sys.stderr)
        front, fields = read_pouch(group, pages, a.layout)
        checks = _pouch_checks(group, pages, fields)
        name = a.name or fields.get("name") or front.stem
        slug = slugify(a.slug or "") or _same_pouch(existing, fields) or slugify(name)
        if not slug or not re.fullmatch(r"[a-z0-9-]+", slug):
            sys.exit(f"invalid slug derived from {name!r}")
        if slug in existing:
            checks.append("updated")
        record = _merge(existing.get(slug, {}), fields, name, a)

        if record.get("image_credit"):
            checks.append("kept credited picture")
        elif not a.no_image:
            src = Path(a.image) if a.image else front
            record["image"] = (plant_image_path(slug) if a.dry_run
                               else archive_plant_image(src, slug))
        if not a.dry_run:
            PLANTS.mkdir(parents=True, exist_ok=True)
            write_toml(PLANTS / f"{slug}.toml", record)
        existing[slug] = record
        rows.append({"slug": slug, "name": record["name"], "image": record.get("image", "-"),
                     "check": "; ".join(checks)})

    table(rows, ["slug", "name", "image", "check"])
    if a.dry_run:
        print("dry run: nothing written", file=sys.stderr)


# ---------- garden map -------------------------------------------------------
MAP_CONFIG = "map.toml"                  # in data/
MAP_SVG = "media/map/garden.svg"         # relative to data/, like plant pictures
STAMPS_DIR = "media/map/stamps"
STAMP_PX = 256        # stamp pictures are shrunk to at most this many pixels a side
VIEWS_DIR = "media/map/views"         # one SVG per view: the map turned and cropped to a frame
VIEW_MIN = 100        # a frame's shorter side is at least this many drawing units (≈ 2 m)
VIEW_JOIN = 80        # frame strokes whose ends come this close belong to the same frame
MAP_LABELS = "map-labels.csv"            # in data/: handwriting read by `map read`, text hand-corrected
LABEL_COLS = ["key", "layer", "x", "y", "angle", "size", "ocr", "text"]
LABEL_GAP = 12        # strokes this close (drawing units; 12 ≈ 23 cm) belong to the same label
LABEL_SCALE = 6       # pixels per drawing unit when rendering a label for OCR
LINE_BREAK = " | "    # separates a label's lines in map-labels.csv
SVG = "{http://www.w3.org/2000/svg}"
HREFS = ("{http://www.w3.org/1999/xlink}href", "href")
_URL_REF = re.compile(r"url\(#([^)]+)\)")
_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".svg": "image/svg+xml", ".webp": "image/webp"}
for _prefix, _uri in (("", SVG[1:-1]), ("xlink", HREFS[0][1:-5]),
                      ("inkscape", "http://www.inkscape.org/namespaces/inkscape"),
                      ("sodipodi", "http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd")):
    ET.register_namespace(_prefix, _uri)


INKSCAPE_LABEL = "{http://www.inkscape.org/namespaces/inkscape}label"


def layer_name(g: ET.Element) -> str:
    """A layer's name: Inkscape's label if it has one (its id is then "layer1"), else the id,
    which Concepts sets to the layer name."""
    return g.get(INKSCAPE_LABEL) or g.get("id", "")


def load_map_config() -> dict:
    path = DATA / MAP_CONFIG
    if not path.exists():
        sys.exit(f"{path} not found: it names the layers to leave out (the background shows the address)")
    return tomllib.loads(path.read_text(encoding="utf-8"))


def drop_layers(root: ET.Element, names: list[str]) -> list[tuple[str, int, bool]]:
    """Remove the named top-level layers; return (layer, elements, dropped) for every layer."""
    layers = []
    for g in [c for c in root if c.tag == SVG + "g"]:
        name = layer_name(g)
        layers.append((name, sum(1 for _ in g.iter()), name in names))
        if name in names:
            root.remove(g)
    return layers


def _refs(el: ET.Element) -> set[str]:
    """Ids an element points to: href="#id" or url(#id) in any attribute."""
    out = {v[1:] for k, v in el.attrib.items() if k in HREFS and v.startswith("#")}
    return out | {m for v in el.attrib.values() for m in _URL_REF.findall(v)}


def prune_defs(root: ET.Element) -> int:
    """Drop <defs> entries nothing points to any more, such as a dropped layer's picture."""
    defs = [d for d in root.iter(SVG + "defs")]
    entries = {c.get("id"): (d, c) for d in defs for c in d if c.get("id")}
    inside = {id(e) for d in defs for e in d.iter()}
    outside = [e for e in root.iter() if id(e) not in inside]
    wanted, todo = set(), {i for e in outside for i in _refs(e)}
    while todo:
        i = todo.pop()
        if i in wanted or i not in entries:
            continue
        wanted.add(i)
        todo |= {j for e in entries[i][1].iter() for j in _refs(e)}
    for i, (d, c) in entries.items():
        if i not in wanted:
            d.remove(c)
    return len(entries) - len(wanted)


def _data_url(raw: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


def swap_stamps(root: ET.Element, config: dict, write: bool) -> list[dict]:
    """Key each stamp (an embedded picture, placed once or many times) by a hash of its bytes.
    Show the picture map.toml names in its place, else the drawing's own, kept in STAMPS_DIR to
    look at; shrink it to STAMP_PX, and store a picture placed directly (as Inkscape does) once."""
    defs = root.find(SVG + "defs")
    in_defs = {id(e) for e in defs.iter()} if defs is not None else set()
    uses = Counter(next((u.get(h) for h in HREFS if u.get(h)), "")[1:] for u in root.iter(SVG + "use"))
    rows: dict[str, dict] = {}
    for parent in list(root.iter()):
        for im in [c for c in parent if c.tag == SVG + "image"]:
            attr = next((h for h in HREFS if im.get(h, "").startswith("data:")), None)
            if attr is None:
                continue
            key, picture = _stamp_picture(im.get(attr), config, write)
            placed = uses[im.get("id")] if id(im) in in_defs else 1
            if id(im) in in_defs:
                im.set(attr, picture)
            else:
                _place_once(root, parent, im, key, picture)
            rec = config.get(key, {})
            row = rows.setdefault(key, {"stamp": key, "uses": 0, "name": rec.get("name", ""),
                                        "picture": rec.get("image", f"{STAMPS_DIR}/{key}.png"),
                                        "new": key not in config})
            row["uses"] += placed
    return list(rows.values())


def _stamp_picture(href: str, config: dict, write: bool) -> tuple[str, str]:
    """The stamp's key and the data: URL to show: map.toml's picture or the drawing's, shrunk."""
    head, b64 = href.split(",", 1)
    raw = base64.b64decode(b64)
    key = hashlib.sha256(raw).hexdigest()[:8]
    suffix = next((s for s, m in _MIME.items() if m in head), ".png")
    rec = config.get(key, {})
    if "image" in rec:
        path = DATA / rec["image"]
        if not path.is_file():
            sys.exit(f"{MAP_CONFIG}: stamps.{key}: image not found: {path}")
        raw, suffix = path.read_bytes(), path.suffix.lower()
    elif write and not (DATA / STAMPS_DIR / f"{key}{suffix}").exists():
        (DATA / STAMPS_DIR).mkdir(parents=True, exist_ok=True)
        (DATA / STAMPS_DIR / f"{key}{suffix}").write_bytes(raw)
    return key, _data_url(_shrink(raw, suffix), _MIME.get(suffix, "image/png"))


def _place_once(root: ET.Element, parent: ET.Element, im: ET.Element, key: str, picture: str) -> None:
    """Swap a directly placed picture for a <use> of a <symbol> holding it, one per stamp."""
    size = _png_size(picture)
    if size is None:   # not a PNG: leave it in place
        for h in HREFS:
            if im.get(h):
                im.set(h, picture)
        return
    fit = im.get("preserveAspectRatio", "xMidYMid")
    sym_id = f"stamp-{key}" + ("" if fit == "xMidYMid" else f"-{fit}")
    defs = root.find(SVG + "defs")
    if defs is None:
        defs = ET.Element(SVG + "defs")
        root.insert(0, defs)
    if defs.find(f"{SVG}symbol[@id='{sym_id}']") is None:
        sym = ET.SubElement(defs, SVG + "symbol", {"id": sym_id, "viewBox": f"0 0 {size[0]} {size[1]}",
                                                   "preserveAspectRatio": fit})
        ET.SubElement(sym, SVG + "image", {"width": str(size[0]), "height": str(size[1]), HREFS[0]: picture})
    use = ET.Element(SVG + "use", {HREFS[0]: f"#{sym_id}",
                                   **{k: v for k, v in im.attrib.items()
                                      if k in ("x", "y", "width", "height", "transform", "id", "style")}})
    i = list(parent).index(im)
    parent.remove(im)
    parent.insert(i, use)


def _png_size(data_url: str) -> tuple[int, int] | None:
    head, b64 = data_url.split(",", 1)
    if "image/png" not in head:
        return None
    raw = base64.b64decode(b64[:64])
    return int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")


def _shrink(raw: bytes, suffix: str) -> bytes:
    """The picture at most STAMP_PX pixels a side (macOS sips); smaller and vector ones as they are."""
    if suffix not in (".png", ".jpg", ".jpeg"):
        return raw
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"stamp{suffix}"
        path.write_bytes(raw)
        subprocess.run(["sips", "-Z", str(STAMP_PX), str(path)], capture_output=True, check=True)
        shrunk = path.read_bytes()
    return shrunk if len(shrunk) < len(raw) else raw


# A label is a cluster of handwritten strokes in one layer; its key is a hash of its stroke ids,
# which Concepts keeps from one export to the next.
_PATH_TOKEN = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_ARGS = {"M": 2, "L": 2, "T": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "A": 7, "Z": 0}


def _path_points(d: str) -> list[tuple[float, float]]:
    """Every point a path names, end and control points, made absolute: Concepts writes absolute
    commands, Inkscape relative ones ("m 3152,2223 -88,191")."""
    pts: list[tuple[float, float]] = []
    x = y = sx = sy = 0.0
    cmd, args = "M", []
    for tok in _PATH_TOKEN.findall(d.replace(",", " ")):
        if tok.isalpha():
            cmd, args = tok, []
            if cmd in "Zz":
                x, y = sx, sy
            continue
        args.append(float(tok))
        up, rel = cmd.upper(), cmd.islower()
        if len(args) < _ARGS[up]:
            continue
        ox, oy = (x, y) if rel else (0.0, 0.0)
        if up == "H":
            x = args[0] + (x if rel else 0)
        elif up == "V":
            y = args[0] + (y if rel else 0)
        elif up == "A":
            x, y = args[5] + ox, args[6] + oy
        else:
            pts += [(args[i] + ox, args[i + 1] + oy) for i in range(0, len(args) - 2, 2)]
            x, y = args[-2] + ox, args[-1] + oy
        pts.append((x, y))
        if up == "M":
            sx, sy = x, y
            cmd = "l" if rel else "L"   # further pairs after a move are lines
        args = []
    return pts


def _points(el: ET.Element) -> list[tuple[float, float]]:
    """The points of a stroke (path d) or dot (circle)."""
    if el.get("cx"):
        return [(float(el.get("cx")), float(el.get("cy")))]
    return _path_points(el.get("d", ""))


def _box(pts: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs, ys = [x for x, _ in pts], [y for _, y in pts]
    return min(xs), min(ys), max(xs), max(ys)


def cluster_strokes(layer: ET.Element) -> list[list[ET.Element]]:
    """Group the layer's strokes whose boxes come within LABEL_GAP of each other."""
    els = [e for e in layer if _points(e)]
    boxes = [_box(_points(e)) for e in els]
    parent = list(range(len(els)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i, a in enumerate(boxes):
        for j in range(i + 1, len(els)):
            b = boxes[j]
            if a[0] - LABEL_GAP <= b[2] and b[0] - LABEL_GAP <= a[2] and a[1] - LABEL_GAP <= b[3] and b[1] - LABEL_GAP <= a[3]:
                parent[root(i)] = root(j)
    groups: dict[int, list[ET.Element]] = {}
    for i, e in enumerate(els):
        groups.setdefault(root(i), []).append(e)
    return sorted(groups.values(), key=lambda g: _box([p for e in g for p in _points(e)])[1::-1])


def label_key(strokes: list[ET.Element]) -> str:
    return hashlib.sha256(" ".join(sorted(e.get("id", "") for e in strokes)).encode()).hexdigest()[:8]


def _slant(pts: list[tuple[float, float]]) -> float:
    """Direction of the writing in degrees (clockwise, as SVG rotates); 0 unless clearly elongated."""
    mx, my = sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts)
    sxx = sum((x - mx) ** 2 for x, _ in pts)
    syy = sum((y - my) ** 2 for _, y in pts)
    sxy = sum((x - mx) * (y - my) for x, y in pts)
    angle = 0.5 * math.atan2(2 * sxy, sxx - syy)
    spread = math.hypot(sxx - syy, 2 * sxy)
    long_, short = (sxx + syy + spread) / 2, (sxx + syy - spread) / 2
    return math.degrees(angle) if abs(math.degrees(angle)) < 60 and long_ > 4 * max(short, 1e-9) else 0.0


def _turned(pts, angle: float, centre: tuple[float, float]):
    """The points turned by -angle around centre: the writing made level."""
    c, s = math.cos(math.radians(-angle)), math.sin(math.radians(-angle))
    cx, cy = centre
    return [(cx + (x - cx) * c - (y - cy) * s, cy + (x - cx) * s + (y - cy) * c) for x, y in pts]


def _label_shape(strokes: list[ET.Element]) -> dict:
    """Centre, slant and level box (width, height) of a label."""
    pts = [p for e in strokes for p in _points(e)]
    x0, y0, x1, y1 = _box(pts)
    centre = ((x0 + x1) / 2, (y0 + y1) / 2)
    angle = _slant(pts)
    lx0, ly0, lx1, ly1 = _box(_turned(pts, angle, centre))
    return {"centre": centre, "angle": angle, "level": (lx0, ly0, lx1 - lx0, ly1 - ly0)}


def _render_label(root: ET.Element, layer: ET.Element, strokes: list[ET.Element], angle: float,
                  shape: dict, out: Path) -> None:
    """A PNG of just these strokes, turned by -angle so the writing is level."""
    keep = {id(e) for e in strokes}
    for e in layer:
        e.set("display", "inline" if id(e) in keep else "none")
    cx, cy = shape["centre"]
    layer.set("transform", f"rotate({-angle:.2f} {cx:.2f} {cy:.2f})")
    x0, y0, x1, y1 = _box(_turned([p for e in strokes for p in _points(e)], angle, shape["centre"]))
    pad = LABEL_GAP
    w, h = x1 - x0 + 2 * pad, y1 - y0 + 2 * pad
    root.set("viewBox", f"{x0 - pad:.2f} {y0 - pad:.2f} {w:.2f} {h:.2f}")
    root.set("width", str(round(w * LABEL_SCALE)))
    root.set("height", str(round(h * LABEL_SCALE)))
    out.with_suffix(".svg").write_bytes(ET.tostring(root))
    subprocess.run(["rsvg-convert", "-b", "white", str(out.with_suffix(".svg")), "-o", str(out)], check=True)


def _letters(page: OcrPage) -> int:
    return sum(ch.isalpha() for ln in page.lines for ch in ln.text)


def label_sizes() -> dict[str, float]:
    """The named text sizes of map.toml's [label_sizes], in drawing units."""
    path = DATA / MAP_CONFIG
    return tomllib.loads(path.read_text(encoding="utf-8")).get("label_sizes", {}) if path.exists() else {}


def size_name(height: float, sizes: dict[str, float]) -> str:
    """The named size nearest the writing's height (by ratio; hidden ones aside), or the height itself."""
    shown = {n: v for n, v in sizes.items() if v > 0}
    if not shown:
        return f"{height:.1f}"
    return min(shown, key=lambda n: abs(math.log(max(height, 0.1) / shown[n])))


def read_labels(drawing: str, name: str) -> list[dict]:
    """OCR each label of one layer: rendered level and as drawn, keeping the reading with more letters."""
    root = ET.parse(drawing).getroot()
    layer = next((g for g in root if g.tag == SVG + "g" and layer_name(g) == name), None)
    if layer is None:
        sys.exit(f"{drawing}: no layer {name!r}")
    for g in [g for g in root if g.tag == SVG + "g" and g is not layer]:
        root.remove(g)
    labels = [(s, _label_shape(s)) for s in cluster_strokes(layer)]
    sizes = label_sizes()
    with tempfile.TemporaryDirectory() as tmp:
        renders = []
        for i, (strokes, shape) in enumerate(labels):
            for j, angle in enumerate({0.0, shape["angle"]}):
                out = Path(tmp) / f"{i:04d}-{j}.png"
                _render_label(root, layer, strokes, angle, shape, out)
                renders.append((i, out))
        pages = run_ocr([out for _, out in renders], quiet=True)
        best: dict[int, OcrPage] = {}
        for i, out in renders:
            if i not in best or _letters(pages[out]) > _letters(best[i]):
                best[i] = pages[out]
    rows = []
    for i, (strokes, shape) in enumerate(labels):
        lines = [ln.text for ln in best[i].lines]
        _, _, _, h = shape["level"]
        rows.append({"key": label_key(strokes), "layer": name,
                     "x": f"{shape['centre'][0]:.1f}", "y": f"{shape['centre'][1]:.1f}",
                     "angle": f"{shape['angle']:.1f}", "size": size_name(0.7 * h / max(len(lines), 1), sizes),
                     "ocr": LINE_BREAK.join(lines), "text": LINE_BREAK.join(lines)})
    return rows


def load_labels() -> list[dict]:
    path = DATA / MAP_LABELS
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save_labels(rows: list[dict]) -> None:
    with (DATA / MAP_LABELS).open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LABEL_COLS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def merge_labels(old: list[dict], new: list[dict], layer: str) -> list[dict]:
    """New readings of a layer replace its old rows, but a hand-corrected text, and any size, is kept."""
    corrected = {r["key"]: r["text"] for r in old if r["layer"] == layer and r["text"] != r["ocr"]}
    sized = {r["key"]: r["size"] for r in old if r["layer"] == layer}
    for r in new:
        r["text"] = corrected.get(r["key"], r["text"])
        r["size"] = sized.get(r["key"], r["size"])
    return [r for r in old if r["layer"] != layer] + new


def cmd_map_read(a: argparse.Namespace) -> None:
    """Read a layer's handwriting into map-labels.csv, one row per label, text to correct by hand."""
    rows = read_labels(a.drawing, a.layer)
    table([{**r, "text": r["text"][:60]} for r in rows], ["key", "x", "y", "angle", "text"])
    if a.dry_run:
        print(f"\n(dry run) {len(rows)} labels; nothing written")
        return
    save_labels(merge_labels(load_labels(), rows, a.layer))
    print(f"\n{len(rows)} labels of {a.layer} in data/{MAP_LABELS}; correct the text column by hand")


def _unhide(el: ET.Element) -> None:
    style = ";".join(d for d in el.get("style", "").split(";") if d.strip() and d.strip() != "display:none")
    if style:
        el.set("style", style)
    else:
        el.attrib.pop("style", None)
    if el.get("display") == "none":
        del el.attrib["display"]


def write_labels(root: ET.Element, rows: list[dict], sizes: dict[str, float]) -> int:
    """Put a <text> in place of each label that has text; a label left empty keeps its handwriting,
    and one of size 0 is not shown at all."""
    def size(r):
        return float(sizes.get(r["size"], 0) if r["size"] in sizes else r["size"])
    by_key = {(r["layer"], r["key"]): r for r in rows if r["text"].strip() or size(r) == 0}
    done = 0
    for layer in [g for g in root if g.tag == SVG + "g"]:
        if any(k[0] == layer_name(layer) for k in by_key):
            _unhide(layer)   # map-labels.csv, not the drawing, decides which labels show
            root.remove(layer)   # and names go on top, above the stamps
            root.append(layer)
        for strokes in cluster_strokes(layer) if any(k[0] == layer_name(layer) for k in by_key) else []:
            r = by_key.get((layer_name(layer), label_key(strokes)))
            if r is None:
                continue
            for e in strokes:
                layer.remove(e)
            if size(r) > 0:
                layer.append(_text_element(r, size(r)))
            done += 1
    return done


def _text_element(r: dict, size: float) -> ET.Element:
    x, y = float(r["x"]), float(r["y"])
    lines = r["text"].split(LINE_BREAK.strip())
    t = ET.Element(SVG + "text", {
        "x": r["x"], "y": f"{y - size * (len(lines) - 1) / 2:.1f}", "font-size": f"{size:g}",
        "font-family": "Helvetica, Arial, sans-serif", "text-anchor": "middle",
        "dominant-baseline": "central",
        "id": f"label-{r['key']}"})
    for i, line in enumerate(lines):
        span = ET.SubElement(t, SVG + "tspan", {"x": f"{x:g}", "dy": "0" if i == 0 else f"{size:g}"})
        span.text = line.strip()
    return t


# Corrections: what map.toml changes in the drawing on its way to the map, until it is redrawn.
CORRECTION_REACH = 53    # a move finds the stamp whose centre is at most this far (≈ 1 m) from `from`
SHAPES = ("line", "box", "circle")


def correct_map(root: ET.Element, fixes: dict, sizes: dict[str, float]) -> int:
    """Apply map.toml's [corrections]; a move or removal that finds nothing stops the export,
    since the drawing has changed and the correction may be done there."""
    for fix in fixes.get("move", []):
        _move_stamp(root, fix)
    for fix in fixes.get("remove", []):
        _remove_strokes(root, fix)
    shapes = ET.Element(SVG + "g", {"id": "corrections"})
    labels = ET.Element(SVG + "g", {"id": "correction-labels"})
    for i, fix in enumerate(fixes.get("draw", [])):
        if any(k in fix for k in SHAPES):
            shapes.append(_shape(fix))
        if "label" in fix:
            x, y = fix["at"]
            row = {"key": f"correction-{i}", "x": f"{x:g}", "y": f"{y:g}", "text": fix["label"]}
            labels.append(_text_element(row, float(sizes[fix.get("size", "default")])))
    layers = [g for g in root if g.tag == SVG + "g"]
    above = next((g for g in layers if layer_name(g) == fixes.get("below")), None)
    root.insert(list(root).index(above) if above is not None else len(root), shapes)
    root.append(labels)
    return sum(len(fixes.get(k, [])) for k in ("move", "remove", "draw"))


def _move_stamp(root: ET.Element, fix: dict) -> None:
    """Shift the stamp nearest `from` so that its centre lands on `to`."""
    def centre(el):
        x0, y0, x1, y1 = _extent(el)
        return (x0 + x1) / 2, (y0 + y1) / 2
    stamps = [e for g in root if g.tag == SVG + "g" for e in g if e.tag in (SVG + "use", SVG + "g") and _extent(e)]
    el = min(stamps, key=lambda e: math.dist(centre(e), fix["from"]), default=None)
    if el is None or math.dist(centre(el), fix["from"]) > CORRECTION_REACH:
        sys.exit(f"{MAP_CONFIG}: corrections.move {fix['what']!r}: no stamp near {fix['from']}; is it moved in the drawing?")
    x, y = centre(el)
    dx, dy = fix["to"][0] - x, fix["to"][1] - y
    if el.get("x") is not None:
        el.set("x", f"{float(el.get('x')) + dx:.4f}")
        el.set("y", f"{float(el.get('y')) + dy:.4f}")
        return
    m = [float(v) for v in re.fullmatch(r"matrix\(([^)]*)\)", el.get("transform")).group(1).replace(",", " ").split()]
    el.set("transform", "matrix(" + ",".join(f"{v:.8g}" for v in (*m[:4], m[4] + dx, m[5] + dy)) + ")")


def _remove_strokes(root: ET.Element, fix: dict) -> None:
    """Remove the layer's strokes that run between the two `ends`, or lie wholly inside the `box`
    (x, y, width, height)."""
    def hit(pts):
        if "ends" in fix:
            a, b = fix["ends"]
            return any(math.dist(p, pts[0]) < CORRECTION_REACH and math.dist(q, pts[-1]) < CORRECTION_REACH
                       for p, q in ((a, b), (b, a)))
        x, y, w, h = fix["box"]
        return all(x <= px <= x + w and y <= py <= y + h for px, py in pts)
    layer = next((g for g in root if g.tag == SVG + "g" and layer_name(g) == fix["layer"]), None)
    found = [e for e in layer if _points(e) and hit(_points(e))] if layer is not None else []
    if not found:
        sys.exit(f"{MAP_CONFIG}: corrections.remove {fix['what']!r}: nothing there; is it removed in the drawing?")
    print(f"removed {len(found)} strokes: {fix['what']}", file=sys.stderr)
    for e in found:
        layer.remove(e)


def _shape(fix: dict) -> ET.Element:
    """A path for a line through points, a box (centre x, y, width, height, turned by angle) or a circle (x, y, radius)."""
    if "circle" in fix:
        x, y, r = fix["circle"]
        d = f"M {x - r:g} {y:g} A {r:g} {r:g} 0 1 1 {x + r:g} {y:g} A {r:g} {r:g} 0 1 1 {x - r:g} {y:g} Z"
    else:
        pts = fix.get("line")
        if pts is None:
            x, y, w, h = fix["box"]
            level = [(x - w / 2, y - h / 2), (x + w / 2, y - h / 2), (x + w / 2, y + h / 2), (x - w / 2, y + h / 2)]
            pts = _turned(level, -fix.get("angle", 0), (x, y))
        d = "M " + " L ".join(f"{px:.1f} {py:.1f}" for px, py in pts) + (" Z" if "box" in fix else "")
    style = {"d": d, "fill": fix.get("fill", "none"), "stroke": fix.get("colour", "#494445"),
             "stroke-width": f"{fix.get('width', 2.5):g}", "stroke-linecap": "round", "stroke-linejoin": "round"}
    if "dash" in fix:
        style |= {"stroke-dasharray": " ".join(f"{v:g}" for v in fix["dash"]), "stroke-linecap": fix.get("cap", "butt")}
    return ET.Element(SVG + "path", style)


def _check_corrections(fixes: dict, sizes: dict) -> list[str]:
    """Each correction has the keys it needs, before an export trips over it."""
    errors = []
    for kind in ("move", "remove"):
        for fix in fixes.get(kind, []):
            needs = {"from": 2, "to": 2} if kind == "move" else {"ends": 2} if "ends" in fix else {"box": 4}
            errors += [f"corrections.{kind} {fix.get('what', '?')!r}: {k} must be a list of {n}"
                       for k, n in needs.items() if len(fix.get(k, [])) != n]
            errors += [f"corrections.{kind}: {k} missing" for k in ("what", *(["layer"] if kind == "remove" else [])) if k not in fix]
    for fix in fixes.get("draw", []):
        what = fix.get("what", fix.get("label", "?"))
        shapes = [k for k in SHAPES if k in fix]
        if len(shapes) > 1 or not (shapes or "label" in fix):
            errors.append(f"corrections.draw {what!r}: give one of {', '.join(SHAPES)}, or a label")
        if "label" in fix and (len(fix.get("at", [])) != 2 or fix.get("size", "default") not in sizes):
            errors.append(f"corrections.draw {what!r}: a label needs at = [x, y] and a size from [label_sizes]")
    return [f"{MAP_CONFIG}: {e}" for e in errors]


def frame(root: ET.Element, crop: list[float] | None) -> None:
    """Show only the crop box (drawing units) and let the page set the size."""
    if crop:
        root.set("viewBox", " ".join(f"{v:g}" for v in crop))
    root.set("width", "100%")
    root.attrib.pop("height", None)


def scale_bar(root: ET.Element, units_per_metre: float) -> None:
    """A bar in the lower right corner of the view, 10, 5, 2 or 1 m long (the longest that takes up
    at most 40 % of the width), ticked at both ends and halfway."""
    x0, y0, w, h = (float(v) for v in root.get("viewBox").split())
    metres = next((m for m in (10, 5, 2) if m * units_per_metre <= 0.4 * w), 1)
    length = metres * units_per_metre
    margin, tick, size = 0.03 * w, 0.01 * max(w, h), 0.015 * max(w, h)
    right, base = x0 + w - margin, y0 + h - margin
    left = right - length
    style = {"stroke": "#000", "stroke-width": f"{size / 5:g}", "stroke-linecap": "square", "fill": "none"}
    g = ET.SubElement(root, SVG + "g", {"id": "scale-bar"})
    pad = size / 2   # a pale backing, so the bar reads over what is drawn beneath it
    ET.SubElement(g, SVG + "rect", {"x": f"{left - pad:g}", "y": f"{base - tick - size * 1.4 - pad:g}",
                                    "width": f"{length + 2 * pad:g}", "height": f"{tick + size * 1.4 + 2 * pad:g}",
                                    "fill": "#fff", "fill-opacity": "0.8"})
    d = f"M {left:g} {base:g} H {right:g}" + "".join(
        f" M {x:g} {base - tick:g} V {base:g}" for x in (left, left + length / 2, right))
    ET.SubElement(g, SVG + "path", {"d": d, **style})
    label = ET.SubElement(g, SVG + "text", {
        "x": f"{right:g}", "y": f"{base - tick - size / 3:g}", "font-size": f"{size:g}",
        "font-family": "Helvetica, Arial, sans-serif", "text-anchor": "end"})
    label.text = f"{metres} m"


# A view is the map turned and cropped to a frame: a rectangle drawn with straight strokes in
# the frames layer (map.toml's frames_layer). Inside a view every coordinate is still the whole
# map's; the view only adds one rotation and a viewBox.
def _straight(el: ET.Element) -> bool:
    return el.tag == SVG + "path" and not re.search(r"[QqCcSsTtAa]", el.get("d", "")) and 2 <= len(_points(el)) <= 5


def find_frames(root: ET.Element, name: str | None) -> dict[str, dict]:
    """Frames drawn in the layer, keyed by a hash of their stroke ids: centre, level size, angle."""
    layer = next((g for g in root if g.tag == SVG + "g" and layer_name(g) == name), None)
    groups: list[list[ET.Element]] = []
    for el in [e for e in layer if _straight(e)] if layer is not None else []:
        near = [g for g in groups if any(math.dist(p, q) < VIEW_JOIN for p in _points(el)
                                         for e in g for q in _points(e))]
        for g in near:
            groups.remove(g)
        groups.append([e for g in near for e in g] + [el])
    frames = {label_key(g): _frame_shape(g) for g in groups}
    return {k: f for k, f in frames.items() if min(f["width"], f["height"]) >= VIEW_MIN}


def _frame_shape(strokes: list[ET.Element]) -> dict:
    """Turn by the smallest angle (at most 45°) that makes the longest side level."""
    pts = [p for e in strokes for p in _points(e)]
    a, b = max(((p, q) for e in strokes for p, q in zip(_points(e), _points(e)[1:])), key=lambda pq: math.dist(*pq))
    angle = (math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) + 45) % 90 - 45
    centre = (sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts))
    x0, y0, x1, y1 = _box(_turned(pts, angle, centre))
    return {"centre": centre, "angle": angle, "box": (x0, y0, x1 - x0, y1 - y0),
            "width": x1 - x0, "height": y1 - y0}


def _extent(el: ET.Element) -> tuple[float, float, float, float] | None:
    """Box of a layer's child in drawing units: stroke points, a text's anchor, or a placed picture."""
    if _points(el):
        return _box(_points(el))
    if el.get("x") and el.tag == SVG + "text":
        x, y = float(el.get("x")), float(el.get("y"))
        return x, y, x, y
    if el.get("width") and el.get("x") is not None:   # a picture placed directly, or its <use>
        x, y = float(el.get("x", 0)), float(el.get("y", 0))
        w, h = float(el.get("width")), float(el.get("height", 0))
        t = re.fullmatch(r"translate\(([-\d.e]+)[ ,]*([-\d.e]*)\)", el.get("transform", ""))
        dx, dy = (float(t.group(1)), float(t.group(2) or 0)) if t else (0.0, 0.0)
        return x + dx, y + dy, x + dx + w, y + dy + h
    m = re.fullmatch(r"matrix\(([^)]*)\)", el.get("transform", ""))
    inner = next(iter(el), None)
    if m and inner is not None:
        a, b, c, d, e, f = (float(v) for v in m.group(1).replace(",", " ").split())
        w, h = float(inner.get("width", 0)), float(inner.get("height", 0))
        corners = [(a * x + c * y + e, b * x + d * y + f) for x, y in ((0, 0), (w, 0), (0, h), (w, h))]
        return _box(corners)
    return None


def view_svg(root: ET.Element, shape: dict, angle: float, units_per_metre: float | None) -> ET.Element:
    """A copy of the map turned by -angle around the frame's centre and cropped to it; labels kept
    level; what lies outside the frame is left out."""
    view = copy.deepcopy(root)
    cx, cy = shape["centre"]
    box = _box(_corners(shape))   # the frame's extent in drawing units
    for layer in [g for g in view if g.tag == SVG + "g"]:
        for el in list(layer):
            ext = _extent(el)
            if ext and (ext[2] < box[0] or ext[0] > box[2] or ext[3] < box[1] or ext[1] > box[3]):
                layer.remove(el)
            elif el.tag == SVG + "text":
                el.set("transform", f"rotate({angle:.2f} {el.get('x')} {el.get('y')})")
    turn = ET.Element(SVG + "g", {"transform": f"rotate({-angle:.2f} {cx:.1f} {cy:.1f})"})
    for el in [e for e in view if e.tag == SVG + "g"]:
        view.remove(el)
        turn.append(el)
    view.append(turn)
    prune_defs(view)
    frame(view, _level_box(shape, angle))
    if units_per_metre:
        scale_bar(view, units_per_metre)
    return view


def _level_box(shape: dict, angle: float) -> list[float]:
    """The box around the frame once turned by -angle (its own box, for its own angle)."""
    x0, y0, x1, y1 = _box(_turned(_corners(shape), angle, shape["centre"]))
    return [x0, y0, x1 - x0, y1 - y0]


def _corners(shape: dict) -> list[tuple[float, float]]:
    """The frame's corners in drawing units."""
    x, y, w, h = shape["box"]
    level = [(x, y), (x + w, y), (x, y + h), (x + w, y + h)]
    return _turned(level, -shape["angle"], shape["centre"])


def make_views(root: ET.Element, config: dict, frames: dict[str, dict]) -> tuple[dict[str, ET.Element], list[str]]:
    """One view per [views.<name>] whose frame was found; the keys of frames no view names yet."""
    views, named = {}, set()
    for name, rec in config.get("views", {}).items():
        shape = frames.get(rec.get("frame"))
        named.add(rec.get("frame"))
        if shape is None:
            print(f"view {name}: frame {rec.get('frame')!r} not found in {config.get('frames_layer')}",
                  file=sys.stderr)
            continue
        views[name] = view_svg(root, shape, float(rec.get("angle", shape["angle"])), config.get("units_per_metre"))
    return views, [k for k in frames if k not in named]


def cmd_map_export(a: argparse.Namespace) -> None:
    """Write the garden map from a drawing (Concepts SVG export), without its background."""
    config = load_map_config()
    tree = ET.parse(a.drawing)
    root = tree.getroot()
    frames = find_frames(root, config.get("frames_layer"))
    layers = drop_layers(root, config.get("drop_layers", []))
    pruned = prune_defs(root)
    stamps = swap_stamps(root, config.get("stamps", {}), write=not a.dry_run)
    labelled = write_labels(root, load_labels(), config.get("label_sizes", {}))
    corrected = correct_map(root, config.get("corrections", {}), config.get("label_sizes", {}))
    views, unnamed = make_views(root, config, frames)
    frame(root, config.get("crop"))
    if config.get("units_per_metre"):
        scale_bar(root, config["units_per_metre"])
    _export_report(layers, stamps, config.get("views", {}), frames)
    if a.dry_run:
        print(f"\n(dry run) {pruned} unused definitions dropped, {labelled} labels as text or hidden, "
              f"{corrected} corrections; nothing written")
        return
    out = _write_svg(tree.getroot(), MAP_SVG)
    for name, view in views.items():
        _write_svg(view, f"{VIEWS_DIR}/{name}.svg")
    new = [r for r in stamps if r["new"]]
    _append_tables([f"[stamps.{r['stamp']}]   # placed {r['uses']}×" for r in new]
                   + [f'[views.{k}]   # rename the table to name the view\nframe = "{k}"' for k in unnamed])
    print(f"\nwrote data/{MAP_SVG} ({out.stat().st_size // 1024} kB) and {len(views)} views; "
          f"{labelled} labels as text or hidden; {corrected} corrections; {len(new)} new stamps, {len(unnamed)} new views in {MAP_CONFIG}")


def _export_report(layers, stamps, views: dict, frames: dict) -> None:
    table([{"layer": n, "elements": k, "kept": "no" if d else "yes"} for n, k, d in layers],
          ["layer", "elements", "kept"])
    print()
    table(sorted(stamps, key=lambda r: -r["uses"]), ["stamp", "uses", "name", "picture"])
    print()
    name = {rec.get("frame"): n for n, rec in views.items()}
    table([{"view": name.get(k, "(new)"), "frame": k, "angle": f"{f['angle']:.1f}",
            "size": f"{f['width']:.0f} × {f['height']:.0f}"} for k, f in frames.items()],
          ["view", "frame", "angle", "size"])


def _write_svg(root: ET.Element, rel: str) -> Path:
    out = DATA / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(out, encoding="utf-8", xml_declaration=True)
    return out


def _append_tables(tables: list[str]) -> None:
    if tables:
        with (DATA / MAP_CONFIG).open("a", encoding="utf-8") as f:
            f.writelines(f"\n{t}\n" for t in tables)


def check_map() -> list[str]:
    """map.toml parses and every replacement picture exists."""
    path = DATA / MAP_CONFIG
    if not path.exists():
        return []
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        return [f"{MAP_CONFIG}: invalid TOML: {e}"]
    errors = [f"{MAP_CONFIG}: stamps.{k}: image not found: {r['image']}"
              for k, r in config.get("stamps", {}).items() if "image" in r and not (DATA / r["image"]).is_file()]
    sizes = config.get("label_sizes", {})
    errors += _check_corrections(config.get("corrections", {}), sizes)
    for r in load_labels():
        if r["size"] not in sizes and not re.fullmatch(r"\d+(\.\d+)?", r["size"]):
            errors.append(f"{MAP_LABELS}: {r['key']}: size {r['size']!r} is neither a number nor in [label_sizes]")
    return errors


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
    p.add_argument("--qty", type=int, help="seeds (or pellets) in the pouch")
    p.add_argument("--kind", default="flower", help="flower|vegetable|herb|fruit|...")
    p.add_argument("--supplier", default="Impecta")
    p.add_argument("--source", default="", help='e.g. "advent calendar 2026, day 5"')
    p.add_argument("--color", action="append", help="repeatable")
    p.add_argument("--cut", action="store_true", help="good cut flower")
    p.add_argument("--indoor", help="months to sow indoors, e.g. 3-4")
    p.add_argument("--outdoor", help="months to sow outdoors, e.g. 5,6")
    p.add_argument("--harvest", help="months of harvest/bloom, e.g. 7-9")
    p.add_argument("--sun", default="", choices=["", *SUN], help="full|partial|shade")
    p.add_argument("--height", type=int, help="cm")
    p.add_argument("--depth", help="sowing depth in cm, e.g. 0,5 or 1-2")
    p.add_argument("--spacing", help="cm between plants, e.g. 40 or 5-10")
    p.add_argument("--germination", help="days to germinate, e.g. 5-15")
    p.add_argument("--notes", default="")
    p.add_argument("--link", action="append", help="https:// URL of a public page; repeatable")
    p.set_defaults(func=cmd_plant_add)
    p = psub.add_parser("list", help="list varieties")
    p.add_argument("--kind")
    p.add_argument("--color")
    p.add_argument("--cut", action="store_true")
    p.set_defaults(func=cmd_plant_list)
    p = psub.add_parser("show", help="show one variety with history")
    p.add_argument("slug")
    p.set_defaults(func=cmd_plant_show)
    p = psub.add_parser("links", help="find Wikipedia, POWO and supplier pages (network)")
    p.add_argument("slugs", nargs="*", help="plants (default: all)")
    p.add_argument("--write", action="store_true", help="add the new links to the plant files")
    p.set_defaults(func=cmd_plant_links)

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
    p_pouch_ing.add_argument("--no-image", action="store_true", help="skip archiving picture")
    p_pouch_ing.add_argument("--overwrite", nargs="?", const="all", metavar="FIELDS",
                             help="replace existing fields of an existing plant: all, or e.g. latin,notes")
    p_pouch_ing.add_argument("--dry-run", action="store_true", help="parse and preview without writing files")
    p_pouch_ing.add_argument("--quiet", action="store_true", help="suppress progress output on stderr")
    p_pouch_ing.set_defaults(func=cmd_pouch_ingest)


    p_map = sub.add_parser("map", help="the garden map, drawn elsewhere")
    p_map_sub = p_map.add_subparsers(required=True, metavar="action")
    p = p_map_sub.add_parser("export", help=f"write data/{MAP_SVG} from a drawing, as data/{MAP_CONFIG} says")
    p.add_argument("drawing", help="SVG export of the drawing (stays outside the repo)")
    p.add_argument("--dry-run", action="store_true", help="list layers and stamps without writing files")
    p.set_defaults(func=cmd_map_export)
    p = p_map_sub.add_parser("read", help=f"OCR a layer's handwriting into data/{MAP_LABELS}")
    p.add_argument("drawing", help="SVG export of the drawing")
    p.add_argument("--layer", default="Names", help="layer id (Concepts layer name; default Names)")
    p.add_argument("--dry-run", action="store_true", help="show the readings without writing files")
    p.set_defaults(func=cmd_map_read)

    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()
