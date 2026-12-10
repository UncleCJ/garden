# garden

Our plaintext garden: seeds, sowings, journal and cider/jam batches.
Everything is text files in `data/` — readable on GitHub, editable in any editor.

## Quickstart
```sh
garden -h                      # every command has -h
garden plant list              # what seeds do we have?
garden calendar                # what should we sow this month?
garden plant add "Cosmos Purity" --color white --cut --indoor 3-4 --harvest 7-10 \
  --source "advent calendar 2026, day 6"
garden sow cosmos-purity --qty 12 --where windowsill
garden log "Frost last night" --tag weather
garden batch add cider "Aroma + Ingrid Marie" --quantity 12 --rating 4
garden validate                # check before committing
```

## Daily loop
```sh
git pull                       # get the latest
garden ...                     # make changes
git status && git diff         # look at what changed
git add -p && git commit -m "Add day 6 seed: ..."
git push                       # CI checks it; dashboard updates
```

## Seed pouches
```sh
garden pouch ingest data/scans/2026-12-07/IMG_61??.jpg --dry-run   # photos in order: front, back, front, back ...
```
Keep the original photos in `data/scans/`, one folder per day taken (e.g. `data/scans/2026-12-07/`).
The folder is git-ignored: the photos show the suppliers' artwork, so only the plant picture
(the front photo) is committed, in `data/media/plants/`. They are kept so pouches can be ingested again when the
parser improves. They are in CJ's main checkout only.

## Garden map
```sh
garden map read ~/Downloads/Drawing.svg     # handwriting in layer Names -> data/map-labels.csv
garden map export ~/Downloads/Drawing.svg   # Concepts export -> data/media/map/garden.svg (site: Karta)
```
The drawing stays out of the repo; its background layer (with the address) is left out.
Correct the OCR'd names in the `text` column of `data/map-labels.csv`, then export again.
To show another picture for a stamp, name it in `data/map.toml` (see `CONTRACT.md` §2.3).

## More
- `CONTRACT.md` — the full description of data and commands (also for AI sessions).
- Site: GitHub Pages for this repo (see Settings → Pages for the URL), built from `web/` with Hugo.
  Preview locally with `hugo server --source web`.
