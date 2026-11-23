"""Render a structured risk report as a Word document (python-docx)."""

from __future__ import annotations

from io import BytesIO

from docx import Document
from docx.shared import Pt, RGBColor

from ..risk.matrix import format_probability

LEVEL_COLORS = {"Low": "2E7D32", "Medium": "B7791F", "High": "DD6B20", "Critical": "C53030"}


def _table(doc, headers: list[str], rows: list[list[str]], level_col: int | None = None) -> None:
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    for cell, text in zip(table.rows[0].cells, headers):
        run = cell.paragraphs[0].add_run(text)
        run.bold = True
        run.font.size = Pt(9)
    for row in rows:
        cells = table.add_row().cells
        for i, (cell, text) in enumerate(zip(cells, row)):
            run = cell.paragraphs[0].add_run(str(text))
            run.font.size = Pt(9)
            if i == level_col and text in LEVEL_COLORS:
                run.bold = True
                run.font.color.rgb = RGBColor.from_string(LEVEL_COLORS[text])


def build_docx(report: dict) -> bytes:
    doc = Document()
    doc.add_heading(report["title"], level=0)
    doc.add_paragraph(f"As of {report['as_of']}  |  Scope: {report['scope']}  |  Report ID: {report['report_id']}")

    doc.add_heading("Executive summary", level=1)
    doc.add_paragraph(report["summary"])

    if report["actions"]:
        doc.add_heading("Recommended actions", level=1)
        for action in report["actions"]:
            doc.add_paragraph(action, style="List Bullet")

    doc.add_heading("Equipment risk register", level=1)
    _table(
        doc,
        ["ID", "Equipment", "Mfg country", "Required", "Variance (d)", "Delay prob.", "Status", "Overall"],
        [
            [r["id"], r["name"], r["manufacturing_country"], r["required_on_site"], r["variance_days"],
             format_probability(r["delay_probability"]), r["category"], r["overall_level"]]
            for r in report["items"]
        ],
        level_col=7,
    )

    if report["countries"]:
        doc.add_heading("Political & trade risk by country", level=1)
        _table(
            doc,
            ["Country", "Likelihood", "Impact", "Score", "Level", "Drivers", "Sources"],
            [
                [c["country"], c["likelihood"], c["impact"], c["score"], c["level"],
                 ", ".join(c["drivers"]) or "none identified",
                 " ".join(f"[{i}]" for i in c["citation_ids"]) or "-"]
                for c in report["countries"]
            ],
            level_col=4,
        )

    doc.add_heading("Methodology", level=1)
    doc.add_paragraph(
        "Risk score = Likelihood (1-5) x Impact (1-5). Impact is equipment criticality. Schedule likelihood "
        "comes from a logistic delay probability over schedule variance (days late vs. required-on-site). "
        "Political likelihood is assessed per manufacturing country from cited news. Levels: 1-4 Low, "
        "5-9 Medium, 10-14 High, 15-25 Critical. Overall = the higher of schedule and political score."
    )

    if report["citations"]:
        doc.add_heading("Sources", level=1)
        for c in report["citations"]:
            doc.add_paragraph(f"[{c['id']}] {c['title']} - {c['source']} {c['published']}  {c['url']}")

    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()
