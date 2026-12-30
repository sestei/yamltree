#!/usr/bin/env python3
"""Render the yamltree card tree to a printable PDF.

Standalone script, not wired into the Flask app. Lays the tree out
itself (not via Graphviz) and draws strictly horizontal/vertical
connectors in the classic org-chart style: a single trunk line leaves
the parent, meets a bus line, and the bus fans out into one drop per
child. Each card has a white background with a border colored by its
priority (low/med/high), a TRL pillbox, and a "core" designator pillbox.

Usage:
    python3 export_pdf.py [path/to/main.yaml] [-o output.pdf]
    python3 export_pdf.py --direction TB   # root on top, growing down
    python3 export_pdf.py --direction LR   # root on the left, growing right (default)
    python3 export_pdf.py --collapse "Recycling Cavities" --collapse "Arm Cavities"
    python3 export_pdf.py --inherit-trl   # parents without a TRL show the worst descendant's
    python3 export_pdf.py --redact-trl    # TRL badges show a grey "TRL ???" placeholder

Requires the `reportlab` pip package (no system/binary dependency).
"""

import argparse
import colorsys
import os
import re

from reportlab.lib.colors import HexColor
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas
from ruamel.yaml import YAML

from app import TRL_RE, parse_status_tokens

BOX_WIDTH = 190
PAD = 8
TITLE_FONT = "Helvetica-Bold"
BODY_FONT = "Helvetica"
TITLE_SIZE = 11
BODY_SIZE = 8
TITLE_LEADING = 14
BODY_LEADING = 11
SIBLING_GAP = 22
DEPTH_GAP = 56
TRUNK_LENGTH = 20
MARGIN = 40
EDGE_COLOR = "#777777"
BORDER_DEFAULT = "#999999"
BADGE_FONT = "Helvetica-Bold"
BADGE_SIZE = 7
BADGE_HEIGHT = 13
BADGE_PAD_X = 6
COLLAPSE_LINE_LENGTH = 34
COLLAPSE_LABEL_FONT = "Helvetica-Oblique"
COLLAPSE_LABEL_SIZE = 9
COLLAPSE_LABEL_COLOR = "#777777"
REDACTED_BADGE_COLOR = "#999999"
REDACTED_BADGE_TEXT = "TRL ???"
BADGE_GAP = 4
BADGE_ROW_GAP = 4
# Priority no longer gets its own pillbox; it colors the card border instead.
PRIORITY_BORDER_COLORS = {"low": "#2e7d32", "med": "#b8860b", "high": "#c62828"}
CORE_BG_COLOR = "#d6ebff"
CORE_TEXT_COLOR = "#1565c0"
CORE_MISSING_BG_COLOR = "#fde0e0"
CORE_MISSING_TEXT_COLOR = "#c62828"
CORE_MISSING_TEXT = "P-?"


def _hex(r, g, b):
    return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))


def trl_hue(trl):
    return (trl - 1) / 8.0 * 120.0 / 360.0


def trl_border_color(trl):
    """TRL pill color: bold and saturated. No longer used for the card border
    itself (that's driven by priority now), just the TRL badge."""
    return _hex(*colorsys.hls_to_rgb(trl_hue(trl), 0.28, 0.95))


def markdown_to_plain(text):
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[*_`#>]+", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def card_status(card):
    trl = None
    for token in parse_status_tokens(card.get("status")):
        match = TRL_RE.match(token)
        if match:
            trl = int(match.group(1))
    return trl


def card_priority(card):
    """Returns one of 'low'/'med'/'high', or None if missing/unrecognized."""
    raw = card.get("priority")
    if not raw:
        return None
    token = str(raw).strip().casefold()
    return token if token in PRIORITY_BORDER_COLORS else None


def card_core(card):
    """Returns a list of core designators (possibly empty). `core` may be a
    YAML list (the canonical form) or, for convenience/back-compat, a plain
    comma-separated string."""
    raw = card.get("core")
    if raw is None:
        return []
    values = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
    return [str(v).strip() for v in values if str(v).strip()]


def wrap_to_width(text, font, size, max_width):
    words = text.split()
    lines = []
    cur = ""
    for word in words:
        trial = (cur + " " + word).strip()
        if stringWidth(trial, font, size) <= max_width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines or [""]


def format_contact_plain(contact):
    parts = [contact.get("name", "")]
    extra = [v for v in (contact.get("email"), contact.get("institution")) if v]
    if extra:
        parts.append("(" + ", ".join(extra) + ")")
    return " ".join(parts)


class Box:
    def __init__(self, card, depth):
        self.card = card
        self.depth = depth
        self.children = []
        # `primary` = position along the axis siblings are spread on
        # (center-aligned); `secondary` = position along the depth axis
        # (start-aligned). Which screen axis each maps to depends on
        # `direction` and is resolved only when drawing.
        self.primary = 0.0
        self.secondary = 0.0
        self.height = 0.0
        self.trl = None
        self.effective_trl = None
        self.trl_inherited = False
        self.priority = None
        self.core_values = []
        self.badge_rows = []
        self.title_lines = []
        self.contact_lines = []
        self.desc_lines = []
        self.collapsed_count = 0

    def compute_content(self, redact_trl=False):
        self.trl = card_status(self.card)
        self.priority = card_priority(self.card)
        self.core_values = card_core(self.card)
        title = self.card.get("title") or "Untitled"
        avail = BOX_WIDTH - 2 * PAD

        self.title_lines = wrap_to_width(title, TITLE_FONT, TITLE_SIZE, avail)

        for contact in self.card.get("contacts") or []:
            self.contact_lines.extend(
                wrap_to_width(format_contact_plain(contact), BODY_FONT, BODY_SIZE, avail)
            )

        description = self.card.get("description")
        if description and not redact_trl:
            for para in markdown_to_plain(description).split("\n\n"):
                para = " ".join(para.split())
                if para:
                    self.desc_lines.extend(wrap_to_width(para, BODY_FONT, BODY_SIZE, avail))

    def _build_badges(self, redact_trl):
        """Badge specs for the badge row(s): TRL pill (if any) followed by one
        pill per core designator (or a single placeholder pill if none)."""
        badges = []
        if self.effective_trl or redact_trl:
            if redact_trl:
                color = REDACTED_BADGE_COLOR
                text = REDACTED_BADGE_TEXT
                hollow = False
            else:
                color = trl_border_color(self.effective_trl)
                text = "TRL{}".format(self.effective_trl)
                if self.trl_inherited:
                    text += " ✦"
                hollow = self.trl_inherited
            badges.append({"text": text, "fill": color, "text_color": "#ffffff", "hollow": hollow})

        if self.core_values:
            for value in self.core_values:
                badges.append(
                    {"text": value, "fill": CORE_BG_COLOR, "text_color": CORE_TEXT_COLOR, "hollow": False}
                )
        else:
            badges.append(
                {
                    "text": CORE_MISSING_TEXT,
                    "fill": CORE_MISSING_BG_COLOR,
                    "text_color": CORE_MISSING_TEXT_COLOR,
                    "hollow": False,
                }
            )
        return badges

    def _wrap_badges(self, badges, max_width):
        """Greedily flow badges left-to-right, wrapping to a new row when the
        next pill would overflow `max_width`."""
        rows = []
        row = []
        row_width = 0.0
        for badge in badges:
            badge["width"] = stringWidth(badge["text"], BADGE_FONT, BADGE_SIZE) + 2 * BADGE_PAD_X
            added = badge["width"] if not row else badge["width"] + BADGE_GAP
            if row and row_width + added > max_width:
                rows.append(row)
                row = [badge]
                row_width = badge["width"]
            else:
                row.append(badge)
                row_width += added
        if row:
            rows.append(row)
        return rows

    def compute_height(self, redact_trl=False):
        avail = BOX_WIDTH - 2 * PAD
        self.badge_rows = self._wrap_badges(self._build_badges(redact_trl), avail)

        height = PAD * 2 + len(self.title_lines) * TITLE_LEADING
        # The core/placeholder pill is always shown, so the badge row is always present.
        height += 2 + len(self.badge_rows) * BADGE_HEIGHT + (len(self.badge_rows) - 1) * BADGE_ROW_GAP + 4
        if self.contact_lines:
            height += 6 + len(self.contact_lines) * BODY_LEADING
        if self.desc_lines:
            height += 6 + len(self.desc_lines) * BODY_LEADING
        self.height = height


def count_descendants(card):
    total = 0
    for child in card.get("subcards") or []:
        total += 1 + count_descendants(child)
    return total


def build_tree(card, depth=0, collapse_titles=frozenset(), matched=None, redact_trl=False):
    box = Box(card, depth)
    box.compute_content(redact_trl)
    title = (card.get("title") or "Untitled").strip()
    if title.casefold() in collapse_titles:
        if matched is not None:
            matched.add(title.casefold())
        box.collapsed_count = count_descendants(card)
    else:
        for child in card.get("subcards") or []:
            box.children.append(
                build_tree(child, depth + 1, collapse_titles, matched, redact_trl)
            )
    return box


def resolve_trl_inheritance(box, inherit=False, redact_trl=False):
    """A card without its own TRL inherits the lowest (least mature)
    effective TRL among its children, recursively, when `inherit` is
    enabled. Inherited values are flagged so the badge can be marked as
    derived rather than explicit."""
    for child in box.children:
        resolve_trl_inheritance(child, inherit, redact_trl)

    if box.trl is not None:
        box.effective_trl = box.trl
        box.trl_inherited = False
    elif inherit:
        child_trls = [c.effective_trl for c in box.children if c.effective_trl is not None]
        if child_trls:
            box.effective_trl = min(child_trls)
            box.trl_inherited = True

    box.compute_height(redact_trl)


def assign_primary(box, counter, direction):
    """Position siblings along the spread axis: fixed box width when
    stacking left-to-right (TB), actual box height when stacking
    top-to-bottom (LR)."""
    size = BOX_WIDTH if direction == "TB" else box.height
    if not box.children:
        box.primary = counter[0] + size / 2
        counter[0] += size + SIBLING_GAP
    else:
        for child in box.children:
            assign_primary(child, counter, direction)
        box.primary = (box.children[0].primary + box.children[-1].primary) / 2


def assign_secondary(box, direction):
    """Position depth levels along the other axis: TB uses per-row max
    card height (rows of varying-height cards, top-aligned); LR uses a
    fixed column width (every card is BOX_WIDTH wide)."""
    if direction == "TB":
        row_heights = {}

        def collect(b):
            row_heights[b.depth] = max(row_heights.get(b.depth, 0), b.height)
            for c in b.children:
                collect(c)

        collect(box)
        row_top = {}
        offset = 0.0
        for depth in sorted(row_heights):
            row_top[depth] = offset
            offset += row_heights[depth] + DEPTH_GAP
        total = offset - DEPTH_GAP

        def assign(b):
            b.secondary = row_top[b.depth]
            for c in b.children:
                assign(c)

        assign(box)
        return total
    else:
        max_depth = [0]

        def find_max(b):
            max_depth[0] = max(max_depth[0], b.depth)
            for c in b.children:
                find_max(c)

        find_max(box)

        def assign(b):
            b.secondary = b.depth * (BOX_WIDTH + DEPTH_GAP)
            for c in b.children:
                assign(c)

        assign(box)
        return max_depth[0] * (BOX_WIDTH + DEPTH_GAP) + BOX_WIDTH


def box_rect(box, direction, page_width, page_height):
    """Return (x_left, y_bottom) for this box's rectangle."""
    if direction == "TB":
        x_left = MARGIN + box.primary - BOX_WIDTH / 2
        y_top = page_height - MARGIN - box.secondary
        y_bottom = y_top - box.height
    else:
        x_left = MARGIN + box.secondary
        y_center = page_height - MARGIN - box.primary
        y_bottom = y_center - box.height / 2
    return x_left, y_bottom


def draw_box(c, box, direction, page_width, page_height, redact_trl=False):
    x_left, y_bottom = box_rect(box, direction, page_width, page_height)
    y_top = y_bottom + box.height

    border = PRIORITY_BORDER_COLORS.get(box.priority, BORDER_DEFAULT)
    fill = "#ffffff"

    c.setFillColor(HexColor(fill))
    c.rect(x_left, y_bottom, BOX_WIDTH, box.height, fill=1, stroke=0)

    c.setStrokeColor(HexColor(border))
    c.setLineWidth(1.6)
    c.rect(x_left, y_bottom, BOX_WIDTH, box.height, fill=0, stroke=1)

    text_y = y_top - PAD
    c.setFont(TITLE_FONT, TITLE_SIZE)
    c.setFillColor(HexColor("#111111"))
    for line in box.title_lines:
        c.drawString(x_left + PAD, text_y - TITLE_SIZE * 0.85, line)
        text_y -= TITLE_LEADING

    # Badge row(s): TRL pill (if any) followed by one pill per core
    # designator (or a placeholder), wrapping onto further rows as needed.
    text_y -= 2
    for row_i, row in enumerate(box.badge_rows):
        badge_x = x_left + PAD
        badge_bottom = text_y - BADGE_HEIGHT
        for badge in row:
            badge_w = badge["width"]
            if badge["hollow"]:
                # Hollow pill for an inherited (derived, not explicitly set) TRL.
                c.setFillColor(HexColor("#ffffff"))
                c.setStrokeColor(HexColor(badge["fill"]))
                c.setLineWidth(1)
                c.roundRect(badge_x, badge_bottom, badge_w, BADGE_HEIGHT, 3, fill=1, stroke=1)
                c.setFillColor(HexColor(badge["fill"]))
            else:
                c.setFillColor(HexColor(badge["fill"]))
                c.roundRect(badge_x, badge_bottom, badge_w, BADGE_HEIGHT, 3, fill=1, stroke=0)
                c.setFillColor(HexColor(badge["text_color"]))
            c.setFont(BADGE_FONT, BADGE_SIZE)
            c.drawCentredString(
                badge_x + badge_w / 2, badge_bottom + BADGE_HEIGHT / 2 - BADGE_SIZE * 0.35, badge["text"]
            )
            badge_x += badge_w + BADGE_GAP
        is_last_row = row_i == len(box.badge_rows) - 1
        text_y = badge_bottom - (4 if is_last_row else BADGE_ROW_GAP)

    if box.contact_lines:
        text_y -= 6
        c.setFont(BODY_FONT, BODY_SIZE)
        c.setFillColor(HexColor("#555555"))
        for line in box.contact_lines:
            c.drawString(x_left + PAD, text_y, line)
            text_y -= BODY_LEADING

    if box.desc_lines:
        text_y -= 6
        c.setFont(BODY_FONT, BODY_SIZE)
        c.setFillColor(HexColor("#333333"))
        for line in box.desc_lines:
            c.drawString(x_left + PAD, text_y, line)
            text_y -= BODY_LEADING

    for child in box.children:
        draw_box(c, child, direction, page_width, page_height, redact_trl=redact_trl)


def collect_collapsed(box, acc):
    if box.collapsed_count:
        acc.append(box)
    for child in box.children:
        collect_collapsed(child, acc)


def collapse_label(box):
    return "+{} hidden".format(box.collapsed_count)


def draw_collapsed_indicator(c, box, direction, page_width, page_height):
    """Draw a dashed line from a collapsed card out to a '+N hidden' label,
    in the same place a single child would sit."""
    x_left, y_bottom = box_rect(box, direction, page_width, page_height)
    label = collapse_label(box)

    c.setStrokeColor(HexColor(EDGE_COLOR))
    c.setLineWidth(1.2)
    c.setDash(3, 3)
    c.setFont(COLLAPSE_LABEL_FONT, COLLAPSE_LABEL_SIZE)
    c.setFillColor(HexColor(COLLAPSE_LABEL_COLOR))

    if direction == "TB":
        x_mid = x_left + BOX_WIDTH / 2
        y_end = y_bottom - COLLAPSE_LINE_LENGTH
        c.line(x_mid, y_bottom, x_mid, y_end)
        c.setDash()
        c.drawCentredString(x_mid, y_end - COLLAPSE_LABEL_SIZE - 2, label)
    else:
        y_mid = y_bottom + box.height / 2
        x_start = x_left + BOX_WIDTH
        x_end = x_start + COLLAPSE_LINE_LENGTH
        c.line(x_start, y_mid, x_end, y_mid)
        c.setDash()
        c.drawString(x_end + 4, y_mid - COLLAPSE_LABEL_SIZE * 0.35, label)


def draw_connectors(c, box, direction, page_width, page_height):
    if box.collapsed_count:
        draw_collapsed_indicator(c, box, direction, page_width, page_height)

    if not box.children:
        return

    c.setStrokeColor(HexColor(EDGE_COLOR))
    c.setLineWidth(1.2)

    if direction == "TB":
        x_left, y_bottom = box_rect(box, direction, page_width, page_height)
        parent_x = x_left + BOX_WIDTH / 2
        bus_y = y_bottom - TRUNK_LENGTH
        first_x = MARGIN + box.children[0].primary
        last_x = MARGIN + box.children[-1].primary

        c.line(parent_x, y_bottom, parent_x, bus_y)
        if last_x != first_x:
            c.line(first_x, bus_y, last_x, bus_y)
        for child in box.children:
            child_x = MARGIN + child.primary
            _, child_y_bottom = box_rect(child, direction, page_width, page_height)
            child_top = child_y_bottom + child.height
            c.line(child_x, bus_y, child_x, child_top)
    else:
        x_left, y_bottom = box_rect(box, direction, page_width, page_height)
        parent_right = x_left + BOX_WIDTH
        parent_y = y_bottom + box.height / 2
        bus_x = parent_right + TRUNK_LENGTH
        first_y = page_height - MARGIN - box.children[0].primary
        last_y = page_height - MARGIN - box.children[-1].primary

        c.line(parent_right, parent_y, bus_x, parent_y)
        if last_y != first_y:
            c.line(bus_x, first_y, bus_x, last_y)
        for child in box.children:
            child_y = page_height - MARGIN - child.primary
            child_left, _ = box_rect(child, direction, page_width, page_height)
            c.line(bus_x, child_y, child_left, child_y)

    for child in box.children:
        draw_connectors(c, child, direction, page_width, page_height)


def draw_metadata(c, root_card, page_height):
    metadata = root_card.get("metadata") or {}
    version = metadata.get("version")
    date = metadata.get("date")
    title = metadata.get("title")
    parts = []
    if title is not None:
        parts.append(title)
    if version is not None:
        parts.append("v{}".format(version))
    if date is not None:
        parts.append(str(date))
    if not parts:
        return

    c.setFont(BODY_FONT, 8)
    c.setFillColor(HexColor("#888888"))
    c.drawString(MARGIN, page_height - MARGIN + 12, "  ·  ".join(parts))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "yaml_file",
        nargs="?",
        default=os.path.join(os.path.dirname(__file__), "main.yaml"),
        help="path to the yamltree YAML file (default: main.yaml)",
    )
    parser.add_argument("-o", "--output", help="output PDF path (default: <yaml name>.pdf)")
    parser.add_argument(
        "--direction",
        choices=["TB", "LR"],
        default="LR",
        help="LR: root on the left, growing right (default). TB: root on top, growing down.",
    )
    parser.add_argument(
        "--collapse",
        action="append",
        default=[],
        metavar="TITLE",
        help="Collapse the subtree under the card with this title (hide its descendants, "
        "showing a '+N hidden' marker instead). May be given multiple times.",
    )
    parser.add_argument(
        "--inherit-trl",
        action="store_true",
        help="A card without its own TRL status shows the lowest (least mature) TRL found "
        "among its descendants, marked with a hollow pill and a ✦. Off by default.",
    )
    parser.add_argument(
        "--redact-trl",
        action="store_true",
        help="Replace every TRL badge with a grey 'TRL ???' placeholder (even on cards with "
        "no TRL set) and omit description text, for sharing the tree without revealing TRL "
        "values or descriptions. Off by default.",
    )
    args = parser.parse_args()

    yaml = YAML(typ="safe")
    with open(args.yaml_file) as f:
        root_card = yaml.load(f)

    collapse_titles = frozenset(t.strip().casefold() for t in args.collapse)
    matched = set()
    root = build_tree(
        root_card, collapse_titles=collapse_titles, matched=matched, redact_trl=args.redact_trl
    )
    for title in args.collapse:
        if title.strip().casefold() not in matched:
            print("Warning: --collapse {!r} did not match any card title".format(title))
    resolve_trl_inheritance(root, inherit=args.inherit_trl, redact_trl=args.redact_trl)

    counter = [0.0]
    assign_primary(root, counter, args.direction)
    primary_extent = max(counter[0] - SIBLING_GAP, BOX_WIDTH if args.direction == "TB" else root.height)

    secondary_extent = assign_secondary(root, args.direction)

    if args.direction == "TB":
        page_width = primary_extent + 2 * MARGIN
        page_height = secondary_extent + 2 * MARGIN
    else:
        page_width = secondary_extent + 2 * MARGIN
        page_height = primary_extent + 2 * MARGIN

    collapsed_boxes = []
    collect_collapsed(root, collapsed_boxes)
    for box in collapsed_boxes:
        label_w = stringWidth(collapse_label(box), COLLAPSE_LABEL_FONT, COLLAPSE_LABEL_SIZE)
        if args.direction == "TB":
            needed = MARGIN + box.secondary + box.height + COLLAPSE_LINE_LENGTH + COLLAPSE_LABEL_SIZE + 10
            page_height = max(page_height, needed)
        else:
            needed = MARGIN + box.secondary + BOX_WIDTH + COLLAPSE_LINE_LENGTH + 4 + label_w + 10
            page_width = max(page_width, needed)

    output = args.output or os.path.splitext(args.yaml_file)[0] + ".pdf"
    c = canvas.Canvas(output, pagesize=(page_width, page_height))
    c.setFillColor(HexColor("#ffffff"))
    c.rect(0, 0, page_width, page_height, fill=1, stroke=0)

    draw_metadata(c, root_card, page_height)
    draw_connectors(c, root, args.direction, page_width, page_height)
    draw_box(c, root, args.direction, page_width, page_height, redact_trl=args.redact_trl)

    c.save()
    print("Wrote {}".format(output))


if __name__ == "__main__":
    main()
