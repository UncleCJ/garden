# /// script
# requires-python = ">=3.11"
# dependencies = ["marimo", "pandas", "plotly"]
# ///
import marimo

app = marimo.App(width="medium")


@app.cell
def _():
    import tomllib
    from pathlib import Path

    import marimo as mo
    import pandas as pd
    import plotly.express as px

    data = (mo.notebook_dir() or Path.cwd()).parent / "data"
    plants = [{"slug": p.stem, **tomllib.loads(p.read_text(encoding="utf-8"))}
              for p in sorted((data / "plants").glob("*.toml"))]
    batches = pd.read_csv(data / "batches.csv")
    mo.md(f"# Garden dashboard\n{len(plants)} varieties, {len(batches)} batches.")
    return batches, mo, pd, plants, px


@app.cell
def _(pd, plants, px):
    rows = [{"plant": p["name"], "activity": act, "month": m}
            for p in plants
            for act in ("sow_indoor", "sow_outdoor", "harvest")
            for m in p.get(act, [])]
    year = pd.DataFrame(rows, columns=["plant", "activity", "month"])
    fig = px.scatter(year, x="month", y="plant", color="activity", symbol="activity",
                     title="Garden year")
    fig.update_xaxes(dtick=1, range=[0.5, 12.5])
    fig.update_traces(marker_size=14)
    fig
    return


@app.cell
def _(batches, mo):
    mo.vstack([mo.md("## Batches"), batches]) if len(batches) else mo.md("_No batches yet._")
    return


if __name__ == "__main__":
    app.run()
