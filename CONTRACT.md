# garden — contract v0.18

> Paste this whole file into an AI session to continue development without the repo.
> It is the source of truth for interfaces. If code and contract disagree, CI fails.
> Generated section: `garden contract CONTRACT.md --write`.

## 1. Purpose & constraints
- Personal garden system for two people: seed catalogue, sowing log, garden journal,
  production batches (cider, jam, juice …), and a garden map drawn elsewhere.
- Repo is PUBLIC: no addresses, no secrets, no personal data beyond first names.
- Single file `garden.py`, **Python ≥ 3.11, standard library only** (argparse, csv,
  tomllib, pathlib, datetime). The public site lives separately in `web/`, a Hugo project
  that reads `data/` directly (plants via Hugo's data folder, the CSV logs as assets) and
  resizes pictures at build time; no Python runs to build it.
- `pages.yml` builds `web/` with Hugo and publishes it to GitHub Pages on each push to main.
  Templates must tolerate missing optional fields and empty logs. Preview: `hugo server --source web`.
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
| article | str | no | supplier's article number, read from the pouch; `pouch ingest` finds the plant by it |
| colors | list[str] | no | lowercase English colour words |
| cut_flower | bool | no | usable in bouquets |
| sow_indoor / sow_outdoor / harvest | list[int] | no | months 1–12, sorted, unique; harvest = bloom for flowers |
| sun | str | no | full / partial / shade |
| height_cm | int | no | |
| sow_depth_cm | list[number] | no | sowing depth: `[0.5]` or a range `[1, 2]`; from "Sådjup: 1-2 cm" or a grid back's icon row |
| spacing_cm | list[number] | no | between plants (Plantavstånd), `[40]` or `[5, 10]`; row spacing is not kept |
| germination_days | list[int] | no | days to germinate, `[5, 15]`; from "Grotid: 5-15 dagar" or the icon row |
| qty | int | no | seeds (or pellets) in the pouch, ≥ 0; read from "Portion: 150 frö" by `pouch ingest` |
| growing | str | no | cultivation instructions, single line, `\n` escaped |
| image | str | no | path relative to data/: media/plants/<slug>.jpg; file must exist |
| image_credit | str | no | for a picture not from our pouch: "author, licence, https://source"; `pouch ingest` then keeps the picture |
| links | list[str] | no | https:// URLs of public pages (Swedish Wikipedia, POWO, the supplier's product page …); labelled by site; `plant links --write` adds one per site not yet linked |
| ocr_text | list[str] | no | OCR lines from the pouch that no field was read from, kept for reference |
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

### 2.3 Map — `data/map.toml` and `data/media/map/`
The map is drawn in Concepts on the iPad and exported as SVG; that drawing stays outside the
repo. `garden map export DRAWING.svg` writes `media/map/garden.svg` from it, as `map.toml` says:
| key | type | notes |
|---|---|---|
| drop_layers | list[str] | top-level layers (by id) left out; the background map tile shows the address, so it must be listed |
| crop | list[number] | `[x, y, width, height]` in the drawing's units; omitted = the whole drawing |
| units_per_metre | number | drawing units per metre; the export draws a 10 m scale bar in the lower right corner |
| label_sizes.`<name>` | number | a named text size for labels, in drawing units: `default` (28) for names on the map, `small` (9) for tight spots, `hidden` (0) |
| frames_layer | str | layer whose frames (rectangles of straight strokes) become views |
| views.`<name>`.frame | str | key of the frame the view shows: first 8 hex of the SHA-256 of its stroke ids |
| views.`<name>`.angle | number | degrees to turn the view by; default: the frame's own, the smallest turn (≤ 45°) that sets its sides level |
| corrections.below | str | layer the drawn corrections go beneath; labels go on top of everything |
| corrections.move | list | `what`, `from`, `to`: the stamp whose centre is nearest `from` (within 53 units) goes to `to` |
| corrections.remove | list | `what`, `layer`, and `ends` (the strokes that run between two points) or `box` (`[x, y, width, height]`, the strokes wholly inside) |
| corrections.draw | list | one of `line` (points), `box` (`[centre x, centre y, width, height]`, turned by `angle`) or `circle` (`[x, y, radius]`), styled by `width`, `colour`, `fill`, `dash`, `cap`; and/or a `label` `at` `[x, y]`, of a `size` from `label_sizes` |
| stamps.`<key>`.name | str | what the stamp stands for |
| stamps.`<key>`.image | str | path relative to data/ of a picture shown in the stamp's place; file must exist |

Corrections change the map without changing the drawing, on every export. A move or removal that
finds nothing stops the export: the drawing has changed, so the correction may no longer be needed.
Why each is there: `docs/yard.md`.

Views: `map export` finds frames in `frames_layer` (straight strokes whose ends meet within 80
units, sides at least 100) and writes `media/map/views/<name>.svg` for each named view: the map
turned around the frame's centre and cropped to it, labels kept level, what lies wholly outside
left out, with its own scale bar (10, 5, 2 or 1 m). Inside a view every coordinate is still the
whole map's. A new frame gets a `[views.<key>]` table; rename the table to name the view.

Scale: lengths in the drawing, `crop` and `map-labels.csv` are in the drawing's own units.
53 units ≈ 1 m (1 unit ≈ 1.9 cm), measured on a line marked "10 m" in the notes layer
(530 units tick to tick); the fenced plot is roughly 40–45 m across. Re-measure if the drawing
is rescaled in Concepts.

Orientation, from CJ's notes layer (New_Layer_33, left out of the map); positions are drawing
units (x right, y down), read with `ocr` and by eye, so approximate:
the main house is the large building top right of the plot, with the kitchen (≈3180,2170) and
the porch (≈2930,2230) on its lower side; "lakeside" is the north-east edge (≈2890,1570), along
the blue shoreline; the wood storage (≈2100,1250) and the play house (≈2320,1290) are the squares at
the top; the sandbox (≈2180,2110) and new plant beds (≈2070,2210) are on
the left; a garden shower (≈3700,2400), the shed (≈3580,2650), the BBQ (≈3510,2820) and the
guest house (≈3690,3060) line the right side; the road and fence run along the left (west)
edge; raspberries grow along the bottom fence (≈2940,3940); the gate is bottom left
(≈2120,4100); the "10 m" scale line is below the plot (≈2540–3070,4360). Some sketches
bottom right (≈3670–4140,4630–5000) have no readable text.

Numbered places, for sowings (`--where`), the journal and conversation; positions approximate:
- `bed-1` … `bed-6`: pallet-collar beds in the leftmost fourth of the main plant bed, numbered
  clockwise from top right: 1–3 down the right column (≈3160–3210,3550–3730), 4–6 up the left
  (≈3110–3160,3570–3750, 4 at the bottom). The digits are drawn on the map.
- `bed-7` … `bed-10`: the four new pallet-collar beds on the lawn, upper left, numbered from the
  bottom: 7 (≈2053,2309), 8 (≈2062,2246), 9 (≈2080,2130), 10 (≈2089,2067). No digits drawn yet.
- `compost-1` … `compost-6`, clockwise, digits drawn: 1–3 the warm composts, circles in a row
  (≈3750–3870,3500–3550); 4–6 the cold ones, rectangles stacked down the fence (≈3950–3980,
  3510–3620).

A stamp is a picture in the drawing (a plant icon), placed once or many times; `<key>` is the
first 8 hex digits of the SHA-256 of its bytes, so it survives re-exports. Stamps with a picture
of their own in `media/map/stamps/` (`rhubarb.png`) name it as `image`; for a new one the export
saves the drawing's picture as `media/map/stamps/<key>.png` and appends a `[stamps.<key>]` table.
In `garden.svg` each picture is shrunk to 256 px a side (macOS `sips`) and stored once: Concepts
already places a picture by `<use>`; one Inkscape embeds at every placement becomes a `<symbol>`.

The drawing may come from Concepts (absolute path coordinates, layer name = the group's id) or
after a pass through Inkscape (relative coordinates, layer name = `inkscape:label`, id `layer1`);
both are read. Object names are not exported. A layer the drawing hides (`display:none`) stays
hidden in the map, except one with labels in `map-labels.csv`: that file decides what shows,
and the layer is drawn on top of the others.

Handwriting comes as pen strokes. `garden map read DRAWING.svg --layer Names` groups a layer's
strokes into labels (strokes within 12 units of each other), renders each label level and as
drawn, reads both with `ocr` and keeps the reading with more letters. It writes one row per label
to `data/map-labels.csv`: `key,layer,x,y,angle,size,ocr,text` — key = first 8 hex of the
SHA-256 of the label's stroke ids; x, y its centre; angle the writing's slant (for reading; text
is set level); size a name from `[label_sizes]` (the one nearest the handwriting) or a number,
0 (`hidden`) to show the label not at all;
lines joined by ` | `. Correct `text` and `size` by hand; reading the layer again keeps a
corrected text and the size. `map export` puts a `<text>` in place of each label with text, and
leaves a label with empty text as handwriting: empty it until the reading is checked.
`garden validate` checks that each size is a name or a number.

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
- `run_ocr(image_paths: list[Path], quiet: bool = False) -> dict[Path, OcrPage]` — one `ocr --json` call; text, confidence and 0–1 top-left box per line, upright.
- `title_line(page: OcrPage) -> str | None` — tallest name-like text; usually the plant name.
- `parse_pouch_lines(lines: list[str], layout: str = "generic", title: str | None = None) -> dict` — no side effects; plant fields from OCR text (front first). Months from labels ("Såtid: feb-mars", "Mognadstid: Juli"), else from Roman numerals where the layout has them ("III-IV"); Såtid is the sowing month, indoors when the text first says "Förkultiveras" or "Sås inomhus" (not "Sås direkt") or the months include planting out. Depth, spacing and germination from labels, else from Impecta's icon row in text order (two cm values are depth and spacing: the height is left blank); germination also from text ("gror på 17-20 dagar"). Notes and growing from the first (Swedish) text: growing from "Odling:" or "Direktsådd:", even mid-line; without either, the first paragraph is the notes.
- `plant_image_path(slug: str) -> str` — `media/plants/<slug>.jpg`, relative to data/.
- `archive_plant_image(src: Path, slug: str) -> str` — runs tools/pouch-image; writes the whole photo (the front, or `--image`) upright as JPEG, returns `plant_image_path(slug)`.
- `pick_front(group: list[Path], pages: dict[Path, OcrPage]) -> Path` — the photo with the fewest lines of text.
- `pick_layout(lines: list[str]) -> str` — the layout whose supplier the text names, else "generic". Layouts (`LAYOUT_PROFILES`): impecta, nelson (Nelson Garden), agronom, weibulls, blomsterlandet (plant tags).
- `front_name(page: OcrPage, layout: str, lines: list[str] | None = None) -> tuple[str | None, str | None]` — (name, article number) by the layout's name rule; `lines` is all the pouch's text, front first.
- `icon_row(page: OcrPage, order: tuple[str, ...]) -> tuple[dict, set[str]]` — (fields, OCR texts used) from a back's icon row, values read left to right and named by the layout's order; nothing unless the count matches.
- `read_pouch(group: list[Path], pages: dict[Path, OcrPage], layout: str | None = None) -> tuple[Path, dict]` — (front, fields) for one pouch; months from labels, else from a month grid.
- `grid_months(page: OcrPage) -> tuple[dict[str, list[int]], set[str]]` — ({"sow": …, "harvest": …}, OCR texts used) from a back's month grid: columns fitted to the header's month numbers, filled cells read by `sample_brightness`.
- `sample_brightness(path: Path, points: list[tuple[float, float]]) -> list[float]` — brightness 0–1 around 0–1 points of the upright photo, via `pouch-image --sample`.
- `wikipedia_links(recs: dict[str, dict]) -> dict[str, str]` — {slug: sv.wikipedia.org article} by Latin name, else Swedish name, else genus; one API call per 50 titles.
- `powo_links(recs: dict[str, dict]) -> dict[str, str]` — {slug: POWO taxon page} by exact Latin name, via Wikidata's POWO IDs (P5037); one SPARQL query.
- `supplier_link(slug: str, rec: dict, sitemap: list[str]) -> str | None` — the supplier's product page from its sitemap (`SUPPLIER_PAGES`), accepted only if it shows the plant's article number.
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
data/media/plants/<slug>.jpg   plant pictures (always JPEG)
web/                           Hugo site -> GitHub Pages: Nu (by month), Kalender, Plantor, a page per plant, Karta
data/map.toml                  map export settings and stamp names
data/map-labels.csv            handwritten labels: OCR reading and corrected text
data/media/map/                garden.svg (derived map), views/<name>.svg and stamps/<key>.png
tools/pouch-image              picture tool: upright JPEG; brightness at points (Swift, compiled on first use)
.github/workflows/validate.yml garden validate + contract check on push/PR
.github/workflows/pages.yml    build web/ with Hugo to Pages on push to main
.github/pull_request_template.md
```
Requires on macOS: `ocr` with `--json` on PATH, and `swiftc` (both tools compile on first use).
`map read` needs `ocr` and `rsvg-convert` (Homebrew librsvg).
`plant links` needs the network (stdlib urllib).
`garden validate` and the contract check need neither, so CI on Linux is unaffected.

## 6. Known gaps / ideas (not implemented)
Bouquet planner (cut flowers by colour × bloom month) · beds on the map (one Concepts layer per
bed?) with bed IDs referenced from sowings · stamps linked to plants · the map's text and stamps
placed from coordinates kept in `map.toml`/`map-labels.csv`, the drawing only the base ·
seeds left (qty minus sowings), sow-by year · row spacing · `rich` output ·
editing/deleting rows via the CLI · production batches on the site ·
month charts on Nelson Garden backs (coloured bars under a month header) and Weibulls backs (a
grid running down the page): `pouch ingest` leaves their months out, so read them by eye. Green
is sowing outdoors, orange (Weibulls) or brown (Nelson) indoors, red harvest. Reading them needs
colour, not only `sample_brightness`, or a cached model stage.

## 7. How to answer (for AI sessions)
Return: (1) new or changed functions in full, (2) the parser snippet for `build_parser()`,
(3) any changes to `CSV_SCHEMAS`/`PLANT_KEYS`, (4) updated hand-written contract
sections, (5) example terminal commands with expected output. Keep it stdlib-only.
Don't rewrite unrelated code. Point out any change that breaks existing data.

<!-- BEGIN GENERATED: garden contract -->
### CLI (generated from argparse)
```
garden plant add NAME [--slug SLUG] [--latin LATIN] [--qty QTY] [--kind KIND=flower] [--supplier SUPPLIER=Impecta] [--source SOURCE] [--color COLOR ...] [--cut] [--indoor INDOOR] [--outdoor OUTDOOR] [--harvest HARVEST] [--sun SUN] [--height HEIGHT] [--depth DEPTH] [--spacing SPACING] [--germination GERMINATION] [--notes NOTES] [--link LINK ...]  # add a variety
garden plant list [--kind KIND] [--color COLOR] [--cut]  # list varieties
garden plant show SLUG  # show one variety with history
garden plant links SLUGS [--write]  # find Wikipedia, POWO and supplier pages (network)
garden calendar [--month MONTH]  # what to sow/harvest this month
garden sow PLANT [--qty QTY] [--where WHERE] [--date DATE=today] [--note NOTE]  # record a sowing
garden log TEXT... [--plant PLANT] [--tag TAG ...] [--date DATE=today]  # write a journal entry
garden journal [--tag TAG] [-n N=20]  # read the journal
garden batch add KIND PRODUCT --quantity QUANTITY [--unit UNIT=l] [--ingredients INGREDIENTS] [--rating RATING] [--note NOTE] [--date DATE=today]  # record a batch
garden batch list [--kind KIND]  # list batches
garden validate  # check all data files (used by CI)
garden contract [FILE] [--write]  # print/check the generated contract block
garden pouch ingest IMAGES... [--pair-size PAIR_SIZE=2] [--layout LAYOUT] [--name NAME] [--slug SLUG] [--supplier SUPPLIER] [--source SOURCE] [--image IMAGE] [--no-image] [--overwrite FIELDS] [--dry-run] [--quiet]  # ingest front/back pouch images
garden map export DRAWING [--dry-run]  # write data/media/map/garden.svg from a drawing, as data/map.toml says
garden map read DRAWING [--layer LAYER=Names] [--dry-run]  # OCR a layer's handwriting into data/map-labels.csv
```

### Plant TOML keys (write order)
`name`, `latin`, `kind`, `supplier`, `source`, `article`, `colors`, `cut_flower`, `sow_indoor`, `sow_outdoor`, `harvest`, `sun`, `height_cm`, `sow_depth_cm`, `spacing_cm`, `germination_days`, `notes`, `qty`, `growing`, `image`, `image_credit`, `links`, `ocr_text`

### CSV headers (exact, first line of each file)
```
data/sowings.csv: date,plant,qty,where,note
data/journal.csv: date,plant,tags,text
data/batches.csv: id,date,kind,product,quantity,unit,ingredients,rating,note
```
<!-- END GENERATED -->

## Changelog
- v0.18 (2026-12-23) — `[corrections]` in map.toml: move, remove, draw and label on every map export; the lawn beds are four, `bed-7`…`bed-10`.
- v0.17 (2026-12-12) — drawings edited in Inkscape: relative paths, layer labels, pictures placed directly; stamps named after their pictures and stored once at 256 px.
- v0.16 (2026-12-10) — no picture cropping: the plant picture is the whole front photo; `garden crop`, `--crop`, `picture_box`, `resolve_crop` and `pouch-image --box/--snap` are gone.
- v0.15 (2026-12-09) — map views: frames drawn in `frames_layer`, `[views.<name>]`, `media/map/views/`; the scale bar fits its view.
- v0.14 (2026-12-09) — a label of size 0 (`hidden`) is not shown; numbered places `bed-1`…`bed-9`, `compost-1`…`compost-6`.
- v0.13 (2026-12-09) — `[label_sizes]` in map.toml; `map-labels.csv` size is a named size; Names back on the map.
- v0.12 (2026-12-09) — garden map: `garden map export` (layers left out, crop, stamps by hash, replacement pictures) and `map read` (handwritten labels OCR'd into `data/map-labels.csv`, written as text); the site shows the map.
- v0.11 (2026-12-09) — the site is a Hugo project in `web/` reading `data/`; the marimo notebook is gone.
- v0.10 (2026-12-07) — pouch layouts for Nelson Garden, Agronom, Weibulls and Blomsterlandet plant tags; `front_name` takes the pouch's lines; `icon_row`.
- v0.9 (2026-12-07) — `sow_depth_cm`, `spacing_cm`, `germination_days` (one value or a range); `plant add --depth/--spacing/--germination`.
- v0.8 (2026-12-07) — `plant links` adds POWO, one link per site.
- v0.7 (2026-12-07) — `image_credit`; `pouch ingest --overwrite FIELDS`; Pages without code.
- v0.6 (2026-12-07) — `plant links`: Wikipedia and supplier pages found and checked.
- v0.5 (2026-12-07) — `links` key; the Pages notebook shows each plant as a card with its picture.
- v0.4 (2026-12-07) — pouch ingest and pictures; `article` key; `qty` is seeds in the pouch (was written as `quantity`); `sun` checked; month grids read from the photo.
- v0.3 (2026-12-05) — GitHub Pages notebook export, repo layout section.
- v0.2 (2026-12-05) — `contract` command, `iso_date`, `build_parser()`.
- v0.1 (2026-12-05) — plants, sowings, journal, batches, calendar, validate.
