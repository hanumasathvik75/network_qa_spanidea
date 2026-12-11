"""Create a polished, single-page PDF from pytest JUnit XML output."""

from __future__ import annotations

import argparse
import json
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import simpleSplit
from reportlab.pdfgen import canvas


ROOT = Path(__file__).resolve().parents[1]
NAVY = colors.HexColor("#10243A")
INK = colors.HexColor("#18324B")
MUTED = colors.HexColor("#61758A")
TEAL = colors.HexColor("#13A89E")
GREEN = colors.HexColor("#138A5B")
PALE_GREEN = colors.HexColor("#E8F6EF")
RED = colors.HexColor("#B93838")
PALE_RED = colors.HexColor("#FCECEC")
PALE_BLUE = colors.HexColor("#F2F6FA")
WHITE = colors.white


def _category(test_name: str) -> str:
    if "ping" in test_name:
        return "End-to-end connectivity"
    if "interface" in test_name:
        return "Interface and IP checks"
    return "OSPF neighbors and routes"


def _load_results(xml_path: Path) -> tuple[list[dict], dict]:
    root = ET.parse(xml_path).getroot()
    cases = []
    for element in root.iter("testcase"):
        result = "passed"
        detail = ""
        if element.find("failure") is not None:
            result = "failed"
            failure = element.find("failure")
            detail = (failure.get("message", "") + " " + (failure.text or "")).strip()
        elif element.find("error") is not None:
            result = "error"
            error = element.find("error")
            detail = (error.get("message", "") + " " + (error.text or "")).strip()
        elif element.find("skipped") is not None:
            result = "skipped"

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


def _project_name() -> str:
    config_path = ROOT / "network" / "qa_config.json"
    try:
        return json.loads(config_path.read_text(encoding="utf-8")).get(
            "project_name", "GNS3 network lab"
        )
    except (OSError, json.JSONDecodeError):
        return "GNS3 network lab"


def _rounded_card(pdf: canvas.Canvas, x: float, y: float, width: float, height: float,
                  fill: colors.Color, radius: int = 12) -> None:
    pdf.setFillColor(fill)
    pdf.roundRect(x, y, width, height, radius, fill=1, stroke=0)


def _draw_report(pdf: canvas.Canvas, cases: list[dict], counts: dict,
                 project: str, source: Path) -> None:
    page_width, page_height = A4
    margin = 42
    total = counts.get("total", 0)
    passed = counts.get("passed", 0)
    failed = counts.get("failed", 0) + counts.get("error", 0)
    skipped = counts.get("skipped", 0)
    success = total > 0 and failed == 0
    status = "ALL CHECKS PASSED" if success else "CHECKS NEED ATTENTION"
    status_color = GREEN if success else RED
    status_fill = PALE_GREEN if success else PALE_RED

    # Header band.
    pdf.setFillColor(NAVY)
    pdf.rect(0, page_height - 172, page_width, 172, fill=1, stroke=0)
    pdf.setFillColor(TEAL)
    pdf.roundRect(margin, page_height - 58, 34, 5, 2, fill=1, stroke=0)
    pdf.setFillColor(WHITE)
    pdf.setFont("Helvetica-Bold", 22)
    pdf.drawString(margin, page_height - 92, "NETWORK QA")
    pdf.setFillColor(colors.HexColor("#D7E4EF"))
    pdf.setFont("Helvetica", 10)
    pdf.drawString(margin, page_height - 113, "OSPF AUTOMATION TEST REPORT")
    pdf.drawRightString(
        page_width - margin,
        page_height - 60,
        datetime.now().astimezone().strftime("%d %b %Y  ·  %H:%M %Z"),
    )
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(margin, page_height - 145, f"GNS3 PROJECT  /  {project}")

    # Overall status banner.
    banner_y = page_height - 218
    _rounded_card(pdf, margin, banner_y, page_width - 2 * margin, 30, status_fill, 9)
    pdf.setFillColor(status_color)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(margin + 14, banner_y + 10, status)
    pdf.setFillColor(MUTED)
    pdf.setFont("Helvetica", 9)
    pdf.drawRightString(page_width - margin - 14, banner_y + 10, source.name)

    # Key figures.
    gap = 12
    card_y = banner_y - 82
    card_h = 66
    card_w = (page_width - 2 * margin - 2 * gap) / 3
    metrics = [
        ("TESTS RUN", str(total), INK),
        ("PASSED", str(passed), GREEN),
        ("FAILED / ERRORS", str(failed), RED if failed else INK),
    ]
    for index, (label, value, color) in enumerate(metrics):
        x = margin + index * (card_w + gap)
        _rounded_card(pdf, x, card_y, card_w, card_h, PALE_BLUE, 10)
        pdf.setFillColor(MUTED)
        pdf.setFont("Helvetica-Bold", 8)
        pdf.drawString(x + 13, card_y + 45, label)
        pdf.setFillColor(color)
        pdf.setFont("Helvetica-Bold", 23)
        pdf.drawString(x + 13, card_y + 15, value)
    pdf.setFillColor(MUTED)
    pdf.setFont("Helvetica", 8)
    pdf.drawRightString(page_width - margin, card_y - 14, f"Skipped: {skipped}")

    # Test category summary.
    section_y = card_y - 48
    pdf.setFillColor(INK)
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawString(margin, section_y, "Validation coverage")
    pdf.setFillColor(MUTED)
    pdf.setFont("Helvetica", 8)
    pdf.drawRightString(page_width - margin, section_y, "RESULTS BY CATEGORY")

    groups: dict[str, list[dict]] = defaultdict(list)
    for case in cases:
        groups[_category(case["name"])].append(case)
    category_order = [
        "OSPF neighbors and routes",
        "Interface and IP checks",
        "End-to-end connectivity",
    ]
    count_right = page_width - margin - 166
    result_right = page_width - margin - 14
    header_y = section_y - 21
    pdf.setFillColor(MUTED)
    pdf.setFont("Helvetica-Bold", 7)
    pdf.drawRightString(count_right, header_y, "CHECKS")
    pdf.drawRightString(result_right, header_y, "PASS / FAIL")

    row_y = section_y - 61
    row_h = 31
    row_gap = 8
    for index, category in enumerate(category_order):
        group = groups.get(category, [])
        group_passed = sum(case["result"] == "passed" for case in group)
        group_failed = sum(case["result"] in {"failed", "error"} for case in group)
        y = row_y - index * (row_h + row_gap)
        _rounded_card(
            pdf,
            margin,
            y,
            page_width - 2 * margin,
            row_h,
            WHITE if index % 2 == 0 else PALE_BLUE,
            8,
        )
        pdf.setFillColor(GREEN if group_failed == 0 else RED)
        pdf.circle(margin + 13, y + row_h / 2, 3, fill=1, stroke=0)
        pdf.setFillColor(INK)
        pdf.setFont("Helvetica-Bold", 9)
        pdf.drawString(margin + 24, y + 11, category)
        pdf.setFillColor(MUTED)
        pdf.setFont("Helvetica", 8)
        pdf.drawRightString(count_right, y + 11, str(len(group)))
        pdf.setFillColor(GREEN if group_failed == 0 else RED)
        pdf.setFont("Helvetica-Bold", 8)
        result_text = f"{group_passed} passed"
        if group_failed:
            result_text += f"  /  {group_failed} failed"
        pdf.drawRightString(result_right, y + 11, result_text)

    # Failure details, if present.
    failure_cases = [case for case in cases if case["result"] in {"failed", "error"}]
    last_row_bottom = row_y - (len(category_order) - 1) * (row_h + row_gap)
    detail_y = last_row_bottom - 24
    if failure_cases:
        pdf.setFillColor(RED)
        pdf.setFont("Helvetica-Bold", 10)
        pdf.drawString(margin, detail_y, "Items needing attention")
        for offset, case in enumerate(failure_cases[:3]):
            item_y = detail_y - 17 - offset * 22
            pdf.setFillColor(RED)
            pdf.circle(margin + 3, item_y + 3, 2, fill=1, stroke=0)
            pdf.setFillColor(INK)
            pdf.setFont("Helvetica-Bold", 7.5)
            pdf.drawString(margin + 12, item_y, case["name"][:78])
            if case["detail"]:
                pdf.setFillColor(MUTED)
                pdf.setFont("Helvetica", 7)
                detail_lines = simpleSplit(case["detail"], "Helvetica", 7, page_width - 2 * margin - 14)
                pdf.drawString(margin + 12, item_y - 9, detail_lines[0][:130])

    # Compact topology strip makes the tested path immediately recognizable.
    topology_y = 217
    pdf.setFillColor(INK)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(margin, topology_y + 27, "TOPOLOGY")
    pdf.setFillColor(MUTED)
    pdf.setFont("Helvetica", 7.5)
    pdf.drawRightString(page_width - margin, topology_y + 27, "6 ROUTERS  ·  5 ETHERNET LINKS")
    labels = ("CE1", "PE1", "P1", "P2", "PE2", "CE2")
    start_x = margin + 10
    pill_w = 54
    pill_h = 24
    usable = page_width - 2 * margin - 20 - pill_w
    gap_x = (usable - 5 * pill_w) / 5
    for index in range(5):
        x1 = start_x + index * (pill_w + gap_x) + pill_w
        x2 = start_x + (index + 1) * (pill_w + gap_x)
        pdf.setStrokeColor(colors.HexColor("#A8BAC9"))
        pdf.setLineWidth(1.4)
        pdf.line(x1, topology_y + pill_h / 2, x2, topology_y + pill_h / 2)
        pdf.setFillColor(MUTED)
        pdf.setFont("Helvetica", 6.5)
        pdf.drawCentredString((x1 + x2) / 2, topology_y - 11, f"10.0.0.{index * 4}/30")
    for index, label in enumerate(labels):
        x = start_x + index * (pill_w + gap_x)
        _rounded_card(pdf, x, topology_y, pill_w, pill_h, PALE_BLUE, 8)
        pdf.setFillColor(TEAL if label.startswith("P") else INK)
        pdf.setFont("Helvetica-Bold", 8)
        pdf.drawCentredString(x + pill_w / 2, topology_y + 8, label)

    # Footer and lab path.
    pdf.setStrokeColor(colors.HexColor("#DCE5EC"))
    pdf.line(margin, 43, page_width - margin, 43)
    pdf.setFillColor(MUTED)
    pdf.setFont("Helvetica", 7.5)
    pdf.drawString(margin, 29, "OSPF adjacencies  ·  learned routes  ·  interface addressing  ·  bidirectional ping")
    pdf.drawRightString(page_width - margin, 29, "Generated from pytest JUnit results")
    pdf.showPage()


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate a one-page GNS3 QA PDF report.")
    parser.add_argument("junit_xml", type=Path, help="Pytest JUnit XML file")
    parser.add_argument("output_pdf", type=Path, help="Output PDF path")
    args = parser.parse_args()

    if not args.junit_xml.is_file():
        parser.error(f"JUnit XML file does not exist: {args.junit_xml}")
    cases, counts = _load_results(args.junit_xml)
    if not cases:
        parser.error("JUnit XML contains no test cases.")

    args.output_pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(args.output_pdf), pagesize=A4)
    pdf.setTitle(f"Network QA Report - {_project_name()}")
    pdf.setAuthor("Network QA Automation")
    _draw_report(pdf, cases, counts, _project_name(), args.junit_xml)
    pdf.save()
    print(f"Created one-page PDF report: {args.output_pdf}")
    print(
        f"Result: {counts.get('passed', 0)}/{counts.get('total', 0)} passed, "
        f"{counts.get('failed', 0) + counts.get('error', 0)} failed/error(s), "
        f"{counts.get('skipped', 0)} skipped."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
