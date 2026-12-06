# garden — contract v0.3

> Paste this whole file into an AI session to continue development without the repo.
> It is the source of truth for interfaces. If code and contract disagree, CI fails.
> Generated section: `garden contract CONTRACT.md --write`.

## 1. Purpose & constraints
- Personal garden system for two people: seed catalogue, sowing log, garden journal,
  production batches (cider, jam, juice …). Garden map planned later.
- Repo is PUBLIC: no addresses, no secrets, no personal data beyond first names.
- Single file `garden.py`, **Python ≥ 3.11, standard library only** (argparse, csv,
  tomllib, pathlib, datetime). Visualisation lives separately in marimo notebooks
  (`notebooks/*.py`, may use pandas/plotly via PEP 723 inline deps).
- Notebooks are not rendered by GitHub; `pages.yml` exports `notebooks/sowing_calendar.py` to
  static HTML on GitHub Pages on each push to main. Notebooks must run headless against
  `data/` (no interactive-only cells required to produce output) and tolerate empty data.
- Plaintext data, human-editable, git-diff-friendly. Users edit files by hand too —
  code must tolerate missing optional fields.
- Output is plain text tables for terminal use; no colours/TTY assumptions yet.

## 2. Data model
Root: `data/` next to `garden.py`, overridable by env `GARDEN_DATA`. All files UTF-8.

### 2.1 Plants — `data/plants/<slug>.toml` (one file per variety)
| key | type | req | notes |
|---|---|---|---|
| name | str | yes | display name, may contain å/ä/ö |
| latin | str | no | |
| kind | str | no | flower, vegetable, herb, fruit … (free text, default flower) |
| supplier | str | no | default "Impecta" |
| source | str | no | e.g. "advent calendar 2026, day 5" |
| colors | list[str] | no | lowercase English colour words |
| cut_flower | bool | no | usable in bouquets |
| sow_indoor / sow_outdoor / harvest | list[int] | no | months 1–12, sorted, unique; harvest = bloom for flowers |
| sun | str | no | full / partial / shade |
| height_cm | int | no | |
| image | str | no | relative path under data/, e.g. media/plants/<slug>.jpg.
| notes | str | no | single line, `\n` escaped |

Invariants: slug == filename stem == `slugify(name)` unless overridden; slug matches
`[a-z0-9-]+`; empty values are omitted, not written as "". Unknown keys are preserved
on write, placed after the known keys.

### 2.2 Logs — CSV, append-only, exact header on line 1
- `sowings.csv` — one row per sowing event. `plant` must be an existing slug.
- `journal.csv` — `plant` optional (empty = general entry); `tags` comma-joined in one field.
- `batches.csv` — `id` = `<kind>-<YYYY>-<NN>` (NN = per-kind, per-year counter, 2 digits);
  `rating` int 1–5 or empty; `quantity` stored as entered (string), `unit` default `l`.
- All `date` fields are ISO `YYYY-MM-DD`. Rows are never rewritten by the CLI;
  corrections are done by hand in an editor and checked with `garden validate`.

## 3. Internal API (stable helpers — reuse, don't duplicate)
- `slugify(text) -> str` — lowercase, å/ä→a, ö→o, non-alnum runs → `-`.
- `months(spec: str|None) -> list[int]` — `"3-5,9"` → `[3,4,5,9]`; drops out-of-range values.
- `fmt_months(list[int]) -> str` — `[3,4]` → `"mar,apr"` (Swedish abbreviations), `[]` → `"-"`.
- `iso_date(s) -> str` — argparse type; `"today"` → today's date; validates `YYYY-MM-DD`.
  Date options use `default="today", type=iso_date` so the generated contract is stable.
- `load_plants() -> dict[slug, dict]` — parses every plant TOML, sorted by slug.
- `write_toml(path, dict)` — flat writer: str/int/float/bool/list only, no tables.
- `read_rows(name) -> list[dict]` / `append_row(name, dict)` — `name` is a key of
  `CSV_SCHEMAS`; creates the file with its header if missing.
- `table(rows, cols)` — prints aligned columns, `(nothing yet)` if empty.
- `need_plant(slug|None)` — exits with a message if a given slug does not exist.
- `build_parser() -> ArgumentParser` — the whole CLI; also used by `contract_block()`.
- run_ocr(image_paths: list[Path]) -> dict[Path, list[str]], parse_pouch_lines(lines: list[str], layout: str = "generic") -> dict
- archive_plant_image(src: Path, slug: str, crop: str | None = None) -> str.
- Command handlers: `cmd_<group>_<action>(a: argparse.Namespace) -> None`,
  wired via `p.set_defaults(func=…)`. Errors: `sys.exit("message")`.

## 4. Extension recipes
- **New command:** write `cmd_x(a)`, register a subparser in `build_parser()` with a
  `help=` string, then `garden contract CONTRACT.md --write`.
- **New plant field:** add to `PLANT_KEYS` (sets write order), add a `plant add` flag,
  add a check in `cmd_validate` if typed, update table 2.1.
- **New log type:** add an entry to `CSV_SCHEMAS`; `validate` covers dates/plants automatically.
- **Schema changes:** add columns only at the END of a CSV, and include a one-off
  migration snippet. Never rename or reorder existing columns or keys.

## 5. Repository layout
```
garden.py                      CLI (this contract)
CONTRACT.md                    this file
README.md                      human quickstart
data/plants/*.toml             catalogue
data/{sowings,journal,batches}.csv
data/media/plants/
notebooks/sowing_calendar.py          marimo notebook -> GitHub Pages
.github/workflows/validate.yml garden validate + contract check on push/PR
.github/workflows/pages.yml    render notebook to Pages on push to main
.github/pull_request_template.md
```

## 6. Known gaps / ideas (not implemented)
Bouquet planner (cut flowers by colour × bloom month) · `beds.toml` garden map with
bed IDs referenced from sowings · seed inventory (packets, seeds left, sow-by year) ·
`rich` output · editing/deleting rows via the CLI · interactive WASM notebook export.

## 7. How to answer (for AI sessions)
Return: (1) new or changed functions in full, (2) the parser snippet for `build_parser()`,
(3) any changes to `CSV_SCHEMAS`/`PLANT_KEYS`, (4) updated hand-written contract
sections, (5) example terminal commands with expected output. Keep it stdlib-only.
Don't rewrite unrelated code. Point out any change that breaks existing data.

<!-- BEGIN GENERATED: garden contract -->
### CLI (generated from argparse)
```
garden plant add NAME [--slug SLUG] [--latin LATIN] [--qty QTY=1] [--kind KIND=flower] [--supplier SUPPLIER=Impecta] [--source SOURCE] [--color COLOR ...] [--cut] [--indoor INDOOR] [--outdoor OUTDOOR] [--harvest HARVEST] [--sun SUN] [--height HEIGHT] [--notes NOTES]  # add a variety
garden plant list [--kind KIND] [--color COLOR] [--cut]  # list varieties
garden plant show SLUG  # show one variety with history
garden calendar [--month MONTH]  # what to sow/harvest this month
garden sow PLANT [--qty QTY] [--where WHERE] [--date DATE=today] [--note NOTE]  # record a sowing
garden log TEXT... [--plant PLANT] [--tag TAG ...] [--date DATE=today]  # write a journal entry
garden journal [--tag TAG] [-n N=20]  # read the journal
garden batch add KIND PRODUCT --quantity QUANTITY [--unit UNIT=l] [--ingredients INGREDIENTS] [--rating RATING] [--note NOTE] [--date DATE=today]  # record a batch
garden batch list [--kind KIND]  # list batches
garden validate  # check all data files (used by CI)
garden contract [FILE] [--write]  # print/check the generated contract block
garden pouch ingest IMAGES... [--pair-size PAIR_SIZE=2] [--layout LAYOUT=generic] [--name NAME] [--slug SLUG] [--supplier SUPPLIER] [--source SOURCE] [--image IMAGE] [--crop CROP] [--no-image] [--overwrite] [--dry-run] [--quiet] [--auto-crop] [--crop-hint CROP_HINT=narrow]  # ingest front/back pouch images
garden crop SLUG IMAGE [--crop CROP] [--dry-run] [--auto-crop] [--crop-hint CROP_HINT=narrow]  # crop and archive a picture for a plant
```

### Plant TOML keys (write order)
`name`, `latin`, `kind`, `supplier`, `source`, `colors`, `cut_flower`, `sow_indoor`, `sow_outdoor`, `harvest`, `sun`, `height_cm`, `notes`, `growing`, `image`, `ocr_text`

### CSV headers (exact, first line of each file)
```
data/sowings.csv: date,plant,qty,where,note
data/journal.csv: date,plant,tags,text
data/batches.csv: id,date,kind,product,quantity,unit,ingredients,rating,note
```
<!-- END GENERATED -->

## Changelog
- v0.3 (2026-12-05) — GitHub Pages notebook export, repo layout section.
- v0.2 (2026-12-05) — `contract` command, `iso_date`, `build_parser()`.
- v0.1 (2026-12-05) — plants, sowings, journal, batches, calendar, validate.
