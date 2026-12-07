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
garden pouch ingest ~/Downloads/IMG_61??.jpg --dry-run   # photos in order: front, back, front, back ...
```
The photos themselves stay out of the repo; only the cropped picture is kept, in
`data/media/plants/`. The December 2026 batch (IMG_6148–6181) is in `~/Downloads` on CJ's Mac.

## More
- `CONTRACT.md` — the full description of data and commands (also for AI sessions).
- `notebooks/sowing_calendar.py` — charts; open with `uvx marimo edit --sandbox notebooks/sowing_calendar.py`.
- Dashboard: GitHub Pages for this repo (see Settings → Pages for the URL).
