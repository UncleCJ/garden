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
The folder is git-ignored: the photos show the suppliers' artwork, so only the cropped picture
is committed, in `data/media/plants/`. They are kept so pouches can be ingested again when the
parser improves. They are in CJ's main checkout only.

## More
- `CONTRACT.md` — the full description of data and commands (also for AI sessions).
- `notebooks/sowing_calendar.py` — charts; open with `uvx marimo edit --sandbox notebooks/sowing_calendar.py`.
- Dashboard: GitHub Pages for this repo (see Settings → Pages for the URL).
