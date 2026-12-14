"""Create a clean, paginated PDF report from pytest JUnit XML output."""

from __future__ import annotations

import argparse
import json
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


ROOT = Path(__file__).resolve().parents[1]
NAVY = colors.HexColor("#10243A")
INK = colors.HexColor("#18324B")
MUTED = colors.HexColor("#61758A")
TEAL = colors.HexColor("#13A89E")
GREEN = colors.HexColor("#138A5B")
PALE_GREEN = colors.HexColor("#E8F6EF")
AMBER = colors.HexColor("#A86900")
PALE_AMBER = colors.HexColor("#FFF4D6")
RED = colors.HexColor("#B93838")
PALE_RED = colors.HexColor("#FCECEC")
PALE_BLUE = colors.HexColor("#F2F6FA")
WHITE = colors.white


def _category(test_name: str) -> str:
    if "ping" in test_name:
        return "End-to-end connectivity"
    if "interface" in test_name:
        return "Interface and IP checks"
    if "neighbor" in test_name or "peer" in test_name or "route" in test_name:
        return "Protocol neighbors and routes"
    if "process" in test_name or "router_id" in test_name:
        return "Protocol process and router ID"
    if "config" in test_name:
        return "Configuration checks"
    return "Protocol and live command checks"


def _load_results(xml_path: Path) -> tuple[list[dict], dict]:
    root = ET.parse(xml_path).getroot()
    cases = []
    for element in root.iter("testcase"):
        result = "passed"
        detail = ""
        if element.find("failure") is not None:
            result = "failed"
            failure = element.find("failure")
            detail = _failure_detail(failure.get("message", ""), failure.text or "")
        elif element.find("error") is not None:
            result = "error"
            error = element.find("error")
            detail = _failure_detail(error.get("message", ""), error.text or "")
        elif element.find("skipped") is not None:
            result = "skipped"
            skipped = element.find("skipped")
            detail = _failure_detail(skipped.get("message", ""), skipped.text or "")

        cases.append(
            {
                "name": element.get("name", "unnamed test"),
                "classname": element.get("classname", ""),
                "result": result,
                "detail": " ".join(detail.split()),
            }
        )

    counts = defaultdict(int)
    for case in cases:
        counts[case["result"]] += 1
    counts["total"] = len(cases)
    counts["passed"] = counts["passed"]
    return cases, dict(counts)


def _failure_detail(message: str, traceback: str) -> str:
    if message.strip():
        return " ".join(message.splitlines()[0].split())
    match = re.search(
        r"(?m)^\s*(?:E\s+)?([\w.]*Error|Failed):\s*(.+?)\s*$",
        traceback,
    )
    if match:
        return f"{match.group(1)}: {' '.join(match.group(2).split())}"
    return " ".join(traceback.split())[:400]


def _project_name() -> str:
    config_path = ROOT / "network" / "qa_config.json"
    try:
        return json.loads(config_path.read_text(encoding="utf-8")).get(
            "project_name", "GNS3 network lab"
        )
    except (OSError, json.JSONDecodeError):
        return "GNS3 network lab"


def _draw_report(output_pdf: Path, cases: list[dict], counts: dict,
                 project: str, source: Path, protocol_override: str | None = None) -> None:
    page_width, page_height = A4
    margin = 42
    content_width = page_width - 2 * margin
    total = counts.get("total", 0)
    passed = counts.get("passed", 0)
    failed = counts.get("failed", 0) + counts.get("error", 0)
    skipped = counts.get("skipped", 0)
    success = total > 0 and failed == 0 and skipped == 0
    incomplete = failed == 0 and skipped > 0
    status = (
        "ALL CHECKS PASSED" if success
        else "CHECKS INCOMPLETE" if incomplete
        else "CHECKS NEED ATTENTION"
    )
    status_color = GREEN if success else AMBER if incomplete else RED
    status_fill = PALE_GREEN if success else PALE_AMBER if incomplete else PALE_RED

    config_path = ROOT / "network" / "qa_config.json"
    try:
        lab_config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        lab_config = {}
    protocol = str(protocol_override or lab_config.get("routing_protocol", "ospf")).upper()

    def draw_page(canvas: canvas.Canvas, _) -> None:
        canvas.saveState()
        canvas.setFillColor(NAVY)
        canvas.rect(0, page_height - 100, page_width, 100, fill=1, stroke=0)
        canvas.setFillColor(TEAL)
        canvas.roundRect(margin, page_height - 31, 34, 5, 2, fill=1, stroke=0)
        canvas.setFillColor(WHITE)
        canvas.setFont("Helvetica-Bold", 21)
        canvas.drawString(margin, page_height - 58, "NETWORK QA")
        canvas.setFillColor(colors.HexColor("#D7E4EF"))
        canvas.setFont("Helvetica", 9)
        canvas.drawString(margin, page_height - 77, f"{protocol} AUTOMATION TEST REPORT")
        canvas.setFont("Helvetica-Bold", 9)
        canvas.drawString(margin, page_height - 92, f"GNS3 PROJECT  /  {project}")
        canvas.setFont("Helvetica", 8)
        canvas.drawRightString(
            page_width - margin,
            page_height - 31,
            datetime.now().astimezone().strftime("%d %b %Y  ·  %H:%M %Z"),
        )
        canvas.setStrokeColor(colors.HexColor("#DCE5EC"))
        canvas.line(margin, 36, page_width - margin, 36)
        canvas.setFillColor(MUTED)
        canvas.setFont("Helvetica", 7.5)
        canvas.drawString(margin, 23, "Generated from pytest JUnit results")
        canvas.drawRightString(page_width - margin, 23, f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name="ReportSection",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=12,
        leading=15,
        textColor=INK,
        spaceBefore=8,
        spaceAfter=6,
        keepWithNext=True,
    ))
    styles.add(ParagraphStyle(
        name="ReportSkipped",
        parent=styles["BodyText"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=11,
        textColor=AMBER,
        spaceBefore=4,
        keepWithNext=True,
    ))
    styles.add(ParagraphStyle(
        name="ReportBody",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=11,
        textColor=INK,
    ))
    styles.add(ParagraphStyle(
        name="ReportMuted",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=7.5,
        leading=10,
        textColor=MUTED,
    ))
    styles.add(ParagraphStyle(
        name="ReportMetric",
        parent=styles["BodyText"],
        fontName="Helvetica-Bold",
        fontSize=19,
        leading=22,
        textColor=INK,
        alignment=1,
    ))
    styles.add(ParagraphStyle(
        name="ReportMetricLabel",
        parent=styles["BodyText"],
        fontName="Helvetica-Bold",
        fontSize=7,
        leading=9,
        textColor=MUTED,
        alignment=1,
    ))
    styles.add(ParagraphStyle(
        name="ReportFailure",
        parent=styles["BodyText"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=11,
        textColor=RED,
        spaceBefore=4,
        keepWithNext=True,
    ))
    styles.add(ParagraphStyle(
        name="ReportTableHeader",
        parent=styles["BodyText"],
        fontName="Helvetica-Bold",
        fontSize=8,
        leading=10,
        textColor=WHITE,
    ))
    styles.add(ParagraphStyle(
        name="ReportCenter",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=7.5,
        leading=9,
        textColor=MUTED,
        alignment=1,
    ))

    doc = SimpleDocTemplate(
        str(output_pdf),
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=116,
        bottomMargin=48,
        title=f"Network QA Report - {project}",
        author="Network QA Automation",
    )
    story = []
    status_text = f"<b>{status}</b>"
    status_table = Table(
        [[
            Paragraph(
                f"<font color='{status_color.hexval()}'>{status_text}</font>",
                styles["ReportBody"],
            ),
            Paragraph(escape(source.name), styles["ReportMuted"]),
        ]],
        colWidths=[content_width * 0.62, content_width * 0.38],
    )
    status_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), status_fill),
        ("TEXTCOLOR", (0, 0), (0, 0), status_color),
        ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
    ]))
    story.extend([status_table, Spacer(1, 10)])

    metric_data = [[
        Paragraph(f"<font color='{INK.hexval()}'>{total}</font>", styles["ReportMetric"]),
        Paragraph(f"<font color='{GREEN.hexval()}'>{passed}</font>", styles["ReportMetric"]),
        Paragraph(f"<font color='{(RED if failed else INK).hexval()}'>{failed}</font>", styles["ReportMetric"]),
        Paragraph(f"<font color='{MUTED.hexval()}'>{skipped}</font>", styles["ReportMetric"]),
    ], [
        Paragraph("TESTS RUN", styles["ReportMetricLabel"]),
        Paragraph("PASSED", styles["ReportMetricLabel"]),
        Paragraph("FAILED / ERRORS", styles["ReportMetricLabel"]),
        Paragraph("SKIPPED", styles["ReportMetricLabel"]),
    ]]
    metrics = Table(metric_data, colWidths=[content_width / 4] * 4, rowHeights=[31, 16])
    metrics.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), PALE_BLUE),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#E2EAF1")),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E2EAF1")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.extend([metrics, Paragraph("Validation coverage", styles["ReportSection"])])

    groups: dict[str, list[dict]] = defaultdict(list)
    for case in cases:
        groups[_category(case["name"])].append(case)
    preferred_order = [
        "Protocol neighbors and routes",
        "Protocol process and router ID",
        "Interface and IP checks",
        "End-to-end connectivity",
        "Configuration checks",
        "Protocol and live command checks",
    ]
    category_order = [category for category in preferred_order if groups.get(category)]
    category_order.extend(
        category for category in sorted(groups) if category not in category_order
    )
    category_rows = [[
        Paragraph("CATEGORY", styles["ReportTableHeader"]),
        Paragraph("CHECKS", styles["ReportTableHeader"]),
        Paragraph("RESULT", styles["ReportTableHeader"]),
    ]]
    for category in category_order:
        group = groups.get(category, [])
        group_passed = sum(case["result"] == "passed" for case in group)
        group_failed = sum(case["result"] in {"failed", "error"} for case in group)
        group_skipped = sum(case["result"] == "skipped" for case in group)
        result_text = f"{group_passed} passed"
        if group_failed:
            result_text += f", {group_failed} failed"
        if group_skipped:
            result_text += f", {group_skipped} skipped"
        category_rows.append([
            Paragraph(escape(category), styles["ReportBody"]),
            Paragraph(str(len(group)), styles["ReportBody"]),
            Paragraph(escape(result_text), styles["ReportBody"]),
        ])
    category_table = Table(
        category_rows,
        colWidths=[content_width * 0.52, content_width * 0.14, content_width * 0.34],
        repeatRows=1,
        hAlign="LEFT",
    )
    category_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), INK),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [WHITE, PALE_BLUE]),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#DCE5EC")),
        ("ALIGN", (1, 1), (1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.extend([category_table, Paragraph("Topology", styles["ReportSection"])])

    router_labels = ("CE1", "PE1", "P1", "P2", "PE2", "CE2")
    link_labels = ("10.0.0.0/30", "10.0.0.4/30", "10.0.0.8/30",
                   "10.0.0.12/30", "10.0.0.16/30")
    topology_row = []
    network_row = []
    router_width = 38
    link_width = (content_width - router_width * len(router_labels)) / len(link_labels)
    column_widths = []
    for index, router in enumerate(router_labels):
        topology_row.append(Paragraph(f"<b>{router}</b>", styles["ReportCenter"]))
        network_row.append("")
        column_widths.append(router_width)
        if index < len(link_labels):
            topology_row.append(Paragraph("—", styles["ReportCenter"]))
            network_row.append(Paragraph(escape(link_labels[index]), styles["ReportCenter"]))
            column_widths.append(link_width)
    topology = Table([topology_row, network_row], colWidths=column_widths, hAlign="LEFT")
    topology.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), PALE_BLUE),
        ("BOX", (0, 0), (-1, 0), 0.5, colors.HexColor("#DCE5EC")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(topology)

    failure_cases = [case for case in cases if case["result"] in {"failed", "error"}]
    skipped_cases = [case for case in cases if case["result"] == "skipped"]
    if failure_cases:
        story.append(Paragraph(
            f"Failed and errored tests ({len(failure_cases)})",
            styles["ReportSection"],
        ))
        for case in failure_cases:
            story.append(Paragraph(escape(case["name"]), styles["ReportFailure"]))
            if case["detail"]:
                story.append(Paragraph(escape(case["detail"]), styles["ReportMuted"]))
            story.append(Spacer(1, 5))
    if skipped_cases:
        story.append(Paragraph(
            f"Skipped tests ({len(skipped_cases)})",
            styles["ReportSection"],
        ))
        for case in skipped_cases:
            story.append(Paragraph(escape(case["name"]), styles["ReportSkipped"]))
            if case["detail"]:
                story.append(Paragraph(escape(case["detail"]), styles["ReportMuted"]))
            story.append(Spacer(1, 5))
    if not failure_cases and not skipped_cases:
        story.append(Spacer(1, 8))
        story.append(Paragraph("All collected tests passed.", styles["ReportBody"]))
    elif not failure_cases and skipped_cases:
        story.append(Spacer(1, 8))
        story.append(Paragraph("Some checks were skipped; see the details above.", styles["ReportBody"]))

    doc.build(story, onFirstPage=draw_page, onLaterPages=draw_page)


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate a GNS3 QA PDF report.")
    parser.add_argument("junit_xml", type=Path, help="Pytest JUnit XML file")
    parser.add_argument("output_pdf", type=Path, help="Output PDF path")
    parser.add_argument(
        "--protocol",
        choices=("ospf", "rip", "bgp", "isis", "static", "mpls", "ldp"),
        help="Protocol shown in the report (defaults to the saved lab protocol).",
    )
    args = parser.parse_args()

    if not args.junit_xml.is_file():
        parser.error(f"JUnit XML file does not exist: {args.junit_xml}")
    cases, counts = _load_results(args.junit_xml)
    if not cases:
        parser.error("JUnit XML contains no test cases.")

    args.output_pdf.parent.mkdir(parents=True, exist_ok=True)
    _draw_report(args.output_pdf, cases, counts, _project_name(), args.junit_xml, args.protocol)
    print(f"Created PDF report: {args.output_pdf}")
    print(
        f"Result: {counts.get('passed', 0)}/{counts.get('total', 0)} passed, "
        f"{counts.get('failed', 0) + counts.get('error', 0)} failed/error(s), "
        f"{counts.get('skipped', 0)} skipped."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
