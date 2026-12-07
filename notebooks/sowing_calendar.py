# /// script
# requires-python = ">=3.11"
# dependencies = ["marimo", "pandas", "pillow", "plotly"]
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
    return batches, data, mo, pd, plants, px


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
def _(data, mo, plants):
    import base64
    import io
    import re
    from html import escape
    from urllib.parse import urlparse

    MONTHS = "JFMAMJJASOND"
    ROWS = (("sow_indoor", "inne", "#7a9cc6"), ("sow_outdoor", "ute", "#8bb174"),
            ("harvest", "skörd", "#e0a458"))
    SUN = {"full": "sol", "partial": "halvskugga", "shade": "skugga"}
    THUMB_PX = 480   # cards are ~260 px wide; twice that for sharp screens

    def thumbnail(path):
        """A small JPEG of the picture: marimo refuses cell outputs over a few MB."""
        from PIL import Image
        with Image.open(path) as im:
            im.thumbnail((THUMB_PX, THUMB_PX * 2))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=75)
        return buf.getvalue()

    def picture(p):
        """The plant's picture as an embedded data: URL, so the exported page carries it."""
        path = data / p["image"] if p.get("image") else None
        if not (path and path.is_file()):
            return '<div class="pic none"></div>'
        b64 = base64.b64encode(thumbnail(path)).decode()
        return f'<img class="pic" src="data:image/jpeg;base64,{b64}" alt="{escape(p["name"])}">'

    def month_strip(p):
        rows = []
        for key, label, colour in ROWS:
            on = set(p.get(key, []))
            if not on:
                continue
            cells = "".join(f'<span style="background:{colour if m in on else "#eee"}">{MONTHS[m - 1]}</span>'
                            for m in range(1, 13))
            rows.append(f"<div class='row'><b>{label}</b>{cells}</div>")
        return f"<div class='months'>{''.join(rows)}</div>" if rows else ""

    def span(v, unit):
        """[1, 2] -> '1–2 cm', [0.5] -> '0,5 cm'."""
        return "–".join(f"{n:g}".replace(".", ",") for n in v) + unit if v else ""

    def facts(p):
        bits = [SUN.get(p.get("sun"), ""),
                f"{p['height_cm']} cm" if p.get("height_cm") else "",
                span(p.get("sow_depth_cm"), " cm djup"),
                span(p.get("spacing_cm"), " cm avstånd"),
                span(p.get("germination_days"), " dagar grotid"),
                f"{p['qty']} frö" if p.get("qty") is not None else "",
                " ".join(filter(None, [p.get("supplier"), p.get("article") and f"art. {p['article']}"])),
                p.get("source", ""),
                ", ".join(p.get("colors", [])),
                "snittblomma" if p.get("cut_flower") else ""]
        return " · ".join(escape(str(b)) for b in bits if b)

    def link_label(url):
        host = urlparse(url).hostname or url
        if host.endswith("wikipedia.org"):
            return "Wikipedia"
        return "POWO" if host == "powo.science.kew.org" else host.removeprefix("www.")

    def credit(p):
        """'author, licence, https://source' -> a small line under the picture, source as a link."""
        text = p.get("image_credit", "")
        if not text:
            return ""
        m = re.search(r",?\s*(https://\S+)$", text)   # the URL may itself contain commas
        if m:
            url = m.group(1)
            source = f'<a href="{escape(url)}" target="_blank" rel="noopener">{escape(link_label(url))}</a>'
            return f"<div class='credit'>Foto: {escape(text[:m.start()])}, {source}</div>"
        return f"<div class='credit'>Foto: {escape(text)}</div>"

    def card(p):
        links = " · ".join(f'<a href="{escape(u)}" target="_blank" rel="noopener">{escape(link_label(u))}</a>'
                           for u in p.get("links", []))
        latin = f"<div class='latin'>{escape(p['latin'])}</div>" if p.get("latin") else ""
        notes = f"<p>{escape(p['notes'])}</p>" if p.get("notes") else ""
        growing = (f"<details><summary>Odling</summary><p>{escape(p['growing'])}</p></details>"
                   if p.get("growing") else "")
        return (f"<div class='card'>{picture(p)}{credit(p)}<div class='body'>"
                f"<div class='name'>{escape(p['name'])}</div>{latin}"
                f"<div class='facts'>{facts(p)}</div>{month_strip(p)}{notes}{growing}"
                f"{f'<div class=links>{links}</div>' if links else ''}</div></div>")

    style = """<style>
    .plants{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:16px}
    .card{border:1px solid #ddd;border-radius:8px;overflow:hidden;display:flex;flex-direction:column}
    .card .pic{width:100%;aspect-ratio:3/4;object-fit:cover;display:block;background:#f3f3f3}
    .card .body{padding:10px 12px;font-size:14px;line-height:1.4}
    .card .name{font-weight:600;font-size:16px}
    .card .latin{font-style:italic;color:#666}
    .card .facts{color:#444;margin:4px 0}
    .card .months .row{display:flex;gap:1px;align-items:center;font-size:10px}
    .card .months .row b{width:3em;font-weight:normal;color:#666}
    .card .months span{flex:1;text-align:center;color:#333;border-radius:2px}
    .card p{margin:6px 0}
    .card .credit{font-size:11px;color:#888;padding:2px 12px 0}
    .card details summary{cursor:pointer;color:#555}
    </style>"""
    kinds = sorted({p.get("kind", "flower") for p in plants})
    sections = [f"<h3>{escape(k)}</h3><div class='plants'>"
                + "".join(card(p) for p in plants if p.get("kind", "flower") == k) + "</div>"
                for k in kinds]
    mo.Html(style + "<h2>Plants</h2>" + "".join(sections)) if plants else mo.md("_No plants yet._")
    return


@app.cell
def _(batches, mo):
    mo.vstack([mo.md("## Batches"), batches]) if len(batches) else mo.md("_No batches yet._")
    return


if __name__ == "__main__":
    app.run()
