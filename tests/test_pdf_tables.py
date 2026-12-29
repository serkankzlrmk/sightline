"""Table reading from PDFs. Every page is drawn here; no report is downloaded."""

import io

import pytest
from PIL import Image
from reportlab.lib.colors import CMYKColorSep
from reportlab.pdfgen import canvas

from reliefweb_api import pdf_tables
from reliefweb_api.pdf_tables import extract_tables

HEIGHT = 842
COLUMNS = (60, 260, 340, 420)
PLAIN = [
    ["Sector", "Target", "Reached", "Share"],
    ["Health", "12,000", "9,000", "75%"],
    ["Nutrition", "8,500", "4,250", "50%"],
    ["Protection", "3,100", "2,790", "90%"],
    ["Shelter", "1,000", "-", "0%"],
]


def _pdf(*pages) -> bytes:
    """One PDF page per drawing function; y runs downwards from the top of the page."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=(595, HEIGHT))
    for draw in pages:
        c.setFont("Helvetica", 9)
        draw(c)
        c.showPage()
    c.save()
    return buffer.getvalue()


def _text(c, x, y, text, size=9.0):
    c.setFont("Helvetica", size)
    c.drawString(x, HEIGHT - y, text)


def _table(c, rows, top=140, pitch=20, columns=COLUMNS):
    for r, row in enumerate(rows):
        for x, text in zip(columns, row, strict=False):
            _text(c, x, top + r * pitch, text)


def _rule(c, y, x0=55, x1=460):
    c.line(x0, HEIGHT - y, x1, HEIGHT - y)


def _only_table(data: bytes):
    result = extract_tables(data)
    assert len(result.tables) == 1, result.rejected
    return result.tables[0]


def _assert_refused(data: bytes, reason: str):
    result = extract_tables(data)
    assert result.tables == []
    assert reason in result.rejected


@pytest.mark.parametrize("style", ["none", "horizontal", "grid"])
def test_reads_a_table_with_and_without_lines(style):
    def draw(c):
        _text(c, 60, 122, "Table 1. People reached by sector")
        _table(c, PLAIN)
        if style != "none":
            for r in range(6):
                _rule(c, 127 + r * 20)
        if style == "grid":
            for x in (55, 250, 330, 410, 460):
                c.line(x, HEIGHT - 127, x, HEIGHT - 227)

    table = _only_table(_pdf(draw))
    assert table.page == 1
    assert table.title == "Table 1. People reached by sector"
    assert table.header == PLAIN[0]
    assert table.rows == PLAIN[1:]


def test_wrapped_title_is_joined():
    def draw(c):
        _text(c, 60, 111, "Table 1. People reached by sector")
        _text(c, 60, 122, "between January and October")
        _table(c, PLAIN)

    assert _only_table(_pdf(draw)).title == "Table 1. People reached by sector between January and October"


def test_page_numbers_start_at_one():
    data = _pdf(lambda c: _text(c, 60, 100, "Cover"), lambda c: _table(c, PLAIN))
    assert _only_table(data).page == 2


@pytest.mark.parametrize("ruled", [True, False])
@pytest.mark.parametrize("position", ["centred", "top"])
def test_wrapped_labels_stay_with_their_row(position, ruled):
    labels = [
        ("Children under five", "treated for malnutrition"),
        ("Women reached with", "cash support"),
        ("Schools", ""),
        ("Clinics", ""),
        ("Camps", ""),
    ]

    def draw(c):
        _table(c, [["Indicator", "Target", "Reached"]], top=120)
        for r, (first, second) in enumerate(labels):
            y = 150 + r * 40
            value_y = y + 5.5 if position == "centred" and second else y
            _text(c, 60, y, first)
            _text(c, 60, y + 11, second)
            _text(c, 260, value_y, f"{r + 1},000")
            _text(c, 340, value_y, f"{r + 1}00")
            if ruled:
                _rule(c, y - 14)

    assert _only_table(_pdf(draw)).rows == [
        ["Children under five treated for malnutrition", "1,000", "100"],
        ["Women reached with cash support", "2,000", "200"],
        ["Schools", "3,000", "300"],
        ["Clinics", "4,000", "400"],
        ["Camps", "5,000", "500"],
    ]


def test_shading_around_rows_does_not_cut_wrapped_labels():
    """Cell shadows reach into the next row; they are not lines between rows."""
    rows = [("Health", ""), ("Association for Relief", "and Development"), ("Shelter", ""), ("Water", ""), ("Food", "")]

    def draw(c):
        _table(c, [["Partner", "Target", "Reached"]], top=120)
        y = 142
        for first, second in rows:
            height = 36 if second else 18
            for edge, shade in ((8, 0.9), (0, 1)):
                c.setFillGray(shade)
                c.rect(55, HEIGHT - (y - 12 + height + edge), 195, height + 2 * edge, stroke=0, fill=1)
            y += height
        c.setFillGray(0)
        y = 142
        for r, (first, second) in enumerate(rows):
            _text(c, 60, y, first, 12)
            _text(c, 260, y, f"{r + 1},000", 12)
            _text(c, 340, y, f"{r + 1}00", 12)
            _text(c, 60, y + 18, second, 12)
            y += 36 if second else 18

    result = extract_tables(_pdf(draw))
    labels = [row[0] for table in result.tables for row in table.rows]
    assert "and Development" not in labels
    assert labels == ["Health", "Association for Relief and Development", "Shelter", "Water", "Food"]


def test_section_rows_are_kept_without_values():
    rows = [PLAIN[0], PLAIN[1], ["Refugees"], *PLAIN[2:]]

    def draw(c):
        _table(c, rows)
        for r in range(7):
            _rule(c, 127 + r * 20)

    table = _only_table(_pdf(draw))
    assert ["Refugees", "", "", ""] in table.rows
    assert ["Nutrition", "8,500", "4,250", "50%"] in table.rows


@pytest.mark.parametrize("mark_size", [5.5, 9.0])
def test_footnote_digits_are_not_part_of_the_number(mark_size):
    def draw(c):
        _table(c, PLAIN)
        x = 260 + c.stringWidth("12,000", "Helvetica", 9)
        _text(c, x, 160 - 4, "21", mark_size)

    assert _only_table(_pdf(draw)).rows[0] == ["Health", "12,000", "9,000", "75%"]


def test_years_are_headers_not_values():
    rows = [["Country", "2024", "2025"], ["Chad", "10", "20"], ["Mali", "30", "40"], ["Niger", "50", "60"]]
    table = _only_table(_pdf(lambda c: _table(c, rows)))
    assert table.header == rows[0]
    assert table.rows == rows[1:]


def test_two_tables_below_each_other_stay_separate():
    second = [["District", "Clinics", "Beds"], ["North", "4", "40"], ["South", "6", "55"], ["East", "2", "18"]]

    def draw(c):
        _table(c, PLAIN)
        _table(c, second, top=300)

    tables = extract_tables(_pdf(draw)).tables
    assert [t.rows for t in tables] == [PLAIN[1:], second[1:]]


def test_side_by_side_tables_are_refused():
    def draw(c):
        _table(c, [row[:3] for row in PLAIN], columns=(40, 150, 200))
        _table(c, [row[:3] for row in PLAIN], columns=(300, 420, 480))

    assert extract_tables(_pdf(draw)).tables == []


def test_chart_with_aligned_first_segment_is_refused():
    """Bar labels line up only near the axis; the rest of the row is further right."""
    names = ["Global", "Africa", "Americas", "Europe", "Asia"]

    def draw(c):
        _table(c, [["Region", "Nascent"]], top=120, columns=(60, 130))
        for r, name in enumerate(names):
            _table(c, [[name, f"{r + 3}%", f"{40 + 7 * r}%"]], top=150 + r * 30, columns=(60, 132, 225 + 37 * r))

    _assert_refused(_pdf(draw), "neighbouring column")


def test_repeated_labels_without_their_group_are_refused():
    rows = [["Measure", "2024", "2025"], *[[n, str(i), str(i + 9)] for i in (1, 2) for n in ("Countries", "Share")]]
    _assert_refused(_pdf(lambda c: _table(c, rows)), "repeated row labels")


def test_repeated_column_headers_are_refused():
    """The week and the year above the columns cannot be assigned with certainty."""
    rows = [["Disease", "Cases", "Share", "Share"], *PLAIN[1:]]
    _assert_refused(_pdf(lambda c: _table(c, rows)), "repeated column headers")


def test_centred_group_headers_tell_repeated_columns_apart():
    columns = (40, 200, 260, 320, 390, 450, 510)  # label column, then the middle of each value column
    names = ["Target", "Result", "Progress"]
    rows = [["Sector", *names, *names]]
    rows += [[sector, *["1,200,000", "900,000", "75%"] * 2] for sector in ("Health", "Shelter", "Water")]

    def centred(c, x, y, text):
        _text(c, x - c.stringWidth(text, "Helvetica", 9) / 2, y, text)

    def draw(c):
        centred(c, 260, 125, "UNICEF and partners response")
        centred(c, 450, 125, "Cluster and sector responses")
        for r, row in enumerate(rows):
            _text(c, 40, 138 + r * 20, row[0])
            for x, text in zip(columns[1:], row[1:], strict=True):
                centred(c, x + (6 if text == "75%" else 0), 138 + r * 20, text)

    assert _only_table(_pdf(draw)).header == [
        "Sector",
        *[f"UNICEF and partners response {n}" for n in names],
        *[f"Cluster and sector responses {n}" for n in names],
    ]


def test_left_aligned_group_headers_are_refused():
    """ "2025" stands over its first column only, so the second share has no year."""

    def draw(c):
        _table(c, [["", "Week", "", "Year"]], top=125, columns=(60, 200, 270, 340))
        rows = [
            ["Disease", "Cases", "Share", "Cases", "Share"],
            *[[d, "1,000", "10%", "9,000", "12%"] for d in ("Flu", "Mumps", "Polio")],
        ]
        _table(c, rows, top=138, columns=(60, 200, 270, 340, 410))

    _assert_refused(_pdf(draw), "unclear group header")


def test_counts_with_a_share_in_parentheses_are_values():
    rows = [
        ["Reason", "2024", "2025"],
        ["Access", "66 (32 %)", "4 (3 %)"],
        ["Fuel", "30", "3"],
        ["Staff", "25", "1"],
        ["Theft", "10", "0"],
    ]
    table = _only_table(_pdf(lambda c: _table(c, rows)))
    assert table.header == rows[0]
    assert table.rows == rows[1:]


def test_letterspaced_header_words_keep_their_order():
    def draw(c):
        _table(c, [["", *PLAIN[0][1:]], *PLAIN[1:]])
        _text(c, 60, 140, "Legal")
        _text(c, 60 + c.stringWidth("Legal", "Helvetica", 9) + 6, 140, "status")

    assert _only_table(_pdf(draw)).header[0] == "Legal status"


def test_text_rows_above_the_numbers_are_not_a_header():
    rows = [
        ["Item", "Amount"],
        *[[f"Blanket type {t}", "pieces"] for t in "abcd"],
        ["Food", "10"],
        ["Rent", "20"],
        ["Fuel", "30"],
    ]
    _assert_refused(_pdf(lambda c: _table(c, rows, pitch=14)), "text rows above the numbers")


def test_text_printed_twice_is_refused():
    def draw(c):
        _table(c, PLAIN)
        _text(c, 60.8, 140, "Sector")

    _assert_refused(_pdf(draw), "overprinted text")


def test_missing_column_header_is_refused():
    rows = [["Sector", "Target", "", "Share"], *PLAIN[1:]]
    _assert_refused(_pdf(lambda c: _table(c, rows)), "missing column header")


def test_label_line_as_far_apart_as_the_rows_is_refused():
    """The line could continue the row above or be a row without values."""

    def draw(c):
        _table(c, [["Indicator", "Target", "Reached"]], top=120)
        for r, name in enumerate(("Item a", "Item b", "Unclear", "Item c", "Item d")):
            _table(c, [[name] if name == "Unclear" else [name, f"{r + 1}0", f"{r + 1}5"]], top=136 + r * 12)

    result = extract_tables(_pdf(draw))
    assert result.tables == []
    assert result.rejected


def test_digits_in_tightly_wrapped_labels_are_kept():
    """The first line stands so close above the second that its digits look raised."""

    def draw(c):
        _table(c, [["Camp", "Clinics", "Reports"]], top=120)
        for r, name in enumerate(("Chakmarkul", "Unchiprang", "Shamlapur")):
            _table(c, [[f"Camp {r + 21}", f"{r + 1}", f"{r + 4}"], [name]], top=150 + r * 40, pitch=7.8)

    assert [row[0] for row in _only_table(_pdf(draw)).rows] == [
        "Camp 21 Chakmarkul",
        "Camp 22 Unchiprang",
        "Camp 23 Shamlapur",
    ]


def test_group_name_between_header_and_rows_is_its_own_row():
    def draw(c):
        _table(c, PLAIN[:1], top=110)
        _text(c, 200, 125, "Northern districts and host communities")
        _table(c, PLAIN[1:], top=145)

    table = _only_table(_pdf(draw))
    assert table.header == PLAIN[0]
    assert table.rows == [["Northern districts and host communities", "", "", ""], *PLAIN[1:]]


def test_header_is_read_past_lines_that_belong_to_other_columns():
    """Lines of a neighbouring text block do not use up the header lines."""

    def draw(c):
        _table(c, [["Sector", "People", "People", "Final"], ["", "targeted", "reached", "share"]], top=110, pitch=10)
        _table(c, PLAIN[1:], top=145)
        for r in range(14):
            _text(c, 540, 90 + r * 5, "note", 5)

    assert _only_table(_pdf(draw)).header == ["Sector", "People targeted", "People reached", "Final share"]


def test_touching_header_cells_are_refused():
    def draw(c):
        _table(c, PLAIN)
        c.setFillGray(1)
        c.rect(255, HEIGHT - 146, 240, 14, stroke=0, fill=1)
        c.setFillGray(0)
        _text(c, 262, 142, "People targeted now")
        _text(c, 262 + c.stringWidth("People targeted now", "Helvetica", 9), 142, "People reached")
        _text(c, 420, 142, "Share")
        c.line(343, HEIGHT - 130, 343, HEIGHT - 230)

    _assert_refused(_pdf(draw), "header cells run together")


def test_running_text_is_not_a_table():
    def draw(c):
        for r in range(12):
            _text(
                c, 60, 100 + r * 12, f"In 2025 partners reached {r + 3},200 people in {r + 2} districts of the country."
            )

    assert extract_tables(_pdf(draw)).tables == []


def test_failing_page_is_skipped(monkeypatch):
    read_page = pdf_tables.read_page

    def fail_on_first(page, number, *rest):
        if number == 1:
            raise ValueError("malformed")
        return read_page(page, number, *rest)

    monkeypatch.setattr(pdf_tables, "read_page", fail_on_first)
    result = extract_tables(_pdf(lambda c: _table(c, PLAIN), lambda c: _table(c, PLAIN)))
    assert result.skipped_pages == [1]
    assert [t.page for t in result.tables] == [2]


def test_very_dense_page_is_skipped(monkeypatch):
    monkeypatch.setattr(pdf_tables, "MAX_PAGE_CHARS", 10)
    result = extract_tables(_pdf(lambda c: _table(c, PLAIN)))
    assert result.skipped_pages == [1]
    assert result.tables == []


def test_section_above_the_first_row_is_not_the_missing_label_header():
    rows = [["", *PLAIN[0][1:]], ["Refugees"], *PLAIN[1:]]
    table = _only_table(_pdf(lambda c: _table(c, rows)))
    assert table.header == ["", *PLAIN[0][1:]]
    assert table.rows[0] == ["Refugees", "", "", ""]


def test_scanned_page_is_skipped():
    """The text layer of a scan comes from character recognition, which misreads digits."""
    image = Image.new("RGB", (60, 84), "white")

    def draw(c):
        c.drawInlineImage(image, 0, 0, 595, HEIGHT)
        _table(c, PLAIN)

    result = extract_tables(_pdf(draw))
    assert result.skipped_pages == [1]
    assert result.tables == []


def test_caption_with_wide_gaps_is_not_a_header():
    def draw(c):
        _text(c, 60, 125, "Table 2.")
        _text(c, 108, 125, "People reached by sector and by month in all districts")
        _table(c, PLAIN)

    table = _only_table(_pdf(draw))
    assert table.header == PLAIN[0]
    assert table.title == "Table 2. People reached by sector and by month in all districts"


def test_line_between_a_row_and_a_close_line_below_is_refused():
    """The second line may be a row of its own, so it must not join the label above."""

    def draw(c):
        _table(c, [["Group", "Target", "Reached"]], top=120)
        for r, name in enumerate(("Total", "Women", "Men", "Girls")):
            _table(c, [[name, f"{r + 1}0", f"{r + 1}5"]], top=145 + r * 30)
            _rule(c, 145 + r * 30 + 2.5)
        _text(c, 60, 156, "Refugees")

    result = extract_tables(_pdf(draw))
    assert result.tables == []
    assert "labels are ambiguous" in result.rejected


@pytest.mark.parametrize("ruled", [True, False])
@pytest.mark.parametrize("text", ["TBD", "Not reported"])
def test_first_row_with_text_instead_of_numbers_is_not_a_header(text, ruled):
    def draw(c):
        _table(c, [PLAIN[0], ["Education", text, text, text], *PLAIN[1:]])
        for r in range(7 if ruled else 0):
            _rule(c, 127 + r * 20)

    _assert_refused(_pdf(draw), "text rows above the numbers")


@pytest.mark.parametrize(("position", "reason"), [(1, "text rows above the numbers"), (4, "row of years")])
def test_values_that_look_like_years_are_not_dropped(position, reason):
    rows = [["Country", "Target", "Reached"], ["Mali", "300", "240"], ["Niger", "500", "410"], ["Sudan", "700", "650"]]
    rows.insert(position, ["Chad", "2010", "1950"])
    _assert_refused(_pdf(lambda c: _table(c, rows)), reason)


def test_group_header_over_an_unclear_set_of_columns_is_refused():
    def draw(c):
        _table(c, [["Sector", "Target", "Reached", "Planned", "Funded"]], columns=(40, 180, 250, 320, 390))
        for r, row in enumerate(PLAIN[1:]):
            values = [row[0], "1,100", "1,200", "1,300", "1,400"]
            _table(c, [values], top=160 + r * 20, columns=(40, 180, 250, 320, 390))
        _text(c, 180, 127, "2024")
        _text(c, 320, 127, "2025")

    _assert_refused(_pdf(draw), "unclear group header")


def test_vertical_lines_show_which_columns_a_group_header_covers():
    def draw(c):
        columns = (60, 205, 275, 345, 415)
        _table(c, [["Sector", "Target", "Reached", "Target", "Reached"]], columns=columns)
        for r, row in enumerate(PLAIN[1:]):
            _table(c, [[row[0], "1,100", "1,200", "1,300", "1,400"]], top=160 + r * 20, columns=columns)
        _text(c, 205, 122, "Refugees")
        _text(c, 345, 122, "Host community")
        for x in (55, 200, 340, 480):
            c.line(x, HEIGHT - 110, x, HEIGHT - 230)
        for x in (270, 410):
            c.line(x, HEIGHT - 127, x, HEIGHT - 230)
        for y in (110, 127, 147, 167, 187, 207, 230):
            _rule(c, y, x1=480)

    assert _only_table(_pdf(draw)).header == [
        "Sector",
        "Refugees Target",
        "Refugees Reached",
        "Host community Target",
        "Host community Reached",
    ]


def test_header_cell_between_two_columns_is_refused():
    def draw(c):
        for r, row in enumerate(PLAIN[1:]):
            _table(c, [[row[0], "1,100", "1,200", "1,300"]], top=160 + r * 20, columns=(60, 280, 380, 480))
        _table(c, [["Sector", "Target", "Reached", "Share"]], columns=(60, 205, 308, 408))

    _assert_refused(_pdf(draw), "header cell between columns")


def test_two_values_with_a_line_between_them_are_not_one_number():
    def draw(c):
        _text(c, 60, 140, "Sector")
        _text(c, 262, 140, "People")
        for r, name in enumerate(["Health", "Water", "Food", "Shelter"]):
            y = 160 + r * 20
            _text(c, 60, y, name)
            _text(c, 260, y, str(12 + r))
            _text(c, 272, y, str(345 + r))
        c.line(271, HEIGHT - 150, 271, HEIGHT - 230)

    _assert_refused(_pdf(draw), "values run together")


@pytest.mark.parametrize("ruled", [True, False])
def test_first_label_with_values_on_its_last_line_is_not_cut(ruled):
    def draw(c):
        _table(c, [["Indicator", "Target", "Reached"]], top=120)
        _text(c, 60, 139, "Children under five")
        for r, label in enumerate(["treated for malnutrition", "Schools", "Clinics", "Camps"]):
            _table(c, [[label, f"{r + 1},000", f"{r + 1}00"]], top=150 + r * 20)
        for y in (127, 157, 177, 197, 217) if ruled else ():
            _rule(c, y)

    _assert_refused(_pdf(draw), "labels do not fit rows")


def test_text_outside_the_visible_page_is_left_out():
    def draw(c):
        c.setCropBox((0, HEIGHT - 230, 595, HEIGHT))
        _table(c, PLAIN)
        _table(c, [["Hidden", "999", "999", "99%"]], top=240)

    assert _only_table(_pdf(draw)).rows == PLAIN[1:]


@pytest.mark.parametrize("top", [120, 240])
def test_white_text_without_a_known_background_refuses_the_table(top):
    """It is either hidden, or a visible group name or total on a background that was missed."""

    def draw(c):
        _table(c, PLAIN)
        c.setFillGray(1)
        _table(c, [["Total", "999", "999", "99%"]], top=top)

    assert extract_tables(_pdf(draw)).tables == []


def test_full_tint_of_a_spot_colour_is_visible():
    def draw(c):
        _table(c, PLAIN[:-1])
        c.setFillColor(CMYKColorSep(0.9, 0.3, 0, 0, spotName="Brand blue"))
        _table(c, PLAIN[-1:], top=220)

    assert _only_table(_pdf(draw)).rows == PLAIN[1:]


def test_white_text_on_a_dark_header_is_read():
    def draw(c):
        c.setFillGray(0.2)
        c.rect(55, HEIGHT - 147, 405, 20, stroke=0, fill=1)
        c.setFillGray(1)
        _table(c, PLAIN[:1])
        c.setFillGray(0)
        _table(c, PLAIN[1:], top=160)

    assert _only_table(_pdf(draw)).header == PLAIN[0]


def test_sparse_last_column_is_not_dropped_silently():
    def draw(c):
        _table(
            c, [["District", "Target", "Reached", "Gap"], *([f"District {a}", "1,000", "900"] for a in "ABCDEFGHIJ")]
        )
        _text(c, 420, 160, "55")
        _text(c, 420, 220, "77")

    _assert_refused(_pdf(draw), "neighbouring column")


def test_text_between_values_is_refused():
    rows = [PLAIN[0], *PLAIN[1:3], ["Education", "planned", "300", "40%"], *PLAIN[3:]]
    _assert_refused(_pdf(lambda c: _table(c, rows)), "text in value column")


def test_mostly_empty_table_is_refused():
    names = ["Health", "Water", "Food", "Shelter", "Camps", "Schools"]
    rows = [PLAIN[0], *([name, *("5" if j == r % 3 else "" for j in range(3))] for r, name in enumerate(names))]
    assert extract_tables(_pdf(lambda c: _table(c, rows))).tables == []


@pytest.mark.parametrize("data", [b"", b"not a pdf", b"%PDF-1.4\nbroken"])
def test_unreadable_file_raises_value_error(data):
    with pytest.raises(ValueError):
        extract_tables(data)


@pytest.mark.parametrize("drawn", ["frame", "band"])
def test_wide_boxes_do_not_make_group_headers(drawn):
    """A frame or a shaded band around several headers says nothing about groups."""

    def draw(c):
        if drawn == "band":
            c.setFillGray(0.85)
            c.rect(250, HEIGHT - 147, 210, 20, stroke=0, fill=1)
            c.setFillGray(0)
        else:
            for x in (55, 250, 460):
                c.line(x, HEIGHT - 127, x, HEIGHT - 230)
        _table(c, PLAIN)

    assert _only_table(_pdf(draw)).header == PLAIN[0]


@pytest.mark.parametrize("top", [115, 122, 126])
def test_group_header_over_the_last_columns_is_not_the_title(top):
    def draw(c):
        _table(c, [["Sector", "Total", "Women", "Men"], *PLAIN[1:]])
        _text(c, 340, top, "Displaced")

    _assert_refused(_pdf(draw), "unclear group header")


def test_group_header_in_one_cell_of_a_full_grid_is_refused():
    def draw(c):
        _table(c, [["Sector", "Target", "Reached", "Gap"], *PLAIN[1:]])
        _text(c, 260, 122, "2024")
        for x in (55, 250, 330, 410, 490):
            c.line(x, HEIGHT - 110, x, HEIGHT - 230)
        for y in (110, 128, 147, 167, 187, 207, 230):
            _rule(c, y, x1=490)

    _assert_refused(_pdf(draw), "unclear group header")


@pytest.mark.parametrize("position", [1, 3])
def test_text_row_is_not_a_header_when_later_labels_wrap(position):
    def draw(c):
        rows = [["Sector", "Target", "Reached", "Share"]]
        rows += [[name, "1,200", "900", "75%"] for name in ("Health", "Nutrition", "Protection", "Shelter")]
        rows.insert(position, ["Education", "None", "Low", "TBD"])
        y = 140
        for r, row in enumerate(rows):
            _table(c, [row], top=y)
            if r > 3:
                _text(c, 60, y + 11, "in the northern districts")
            y += 27 if r > 3 else 16

    assert extract_tables(_pdf(draw)).tables == []


def test_unevenly_spaced_label_lines_are_refused():
    """The section name stands almost as close to the row above as a wrapped line."""

    def draw(c):
        _table(c, PLAIN[:1], top=120)
        y = 145
        for row in PLAIN[1:]:
            _table(c, [row], top=y)
            _text(c, 60, y + 11, "in the northern districts")
            if row[0] == "Nutrition":
                _text(c, 60, y + 24, "Eastern region")
                y += 13
            y += 26

    _assert_refused(_pdf(draw), "labels do not fit rows")


def test_count_and_share_separated_by_a_bar_are_one_value():
    rows = [
        ["Region", "Compared", "Improved (n|%)"],
        *([f"Region {a}", "208", f"{n} | 26%"] for n, a in enumerate("ABCD")),
    ]
    assert _only_table(_pdf(lambda c: _table(c, rows))).rows == rows[1:]


def test_last_column_of_another_kind_is_not_cut_off():
    rows = [["Region", "Compared", "Range"], *([f"Region {a}", "208", "10 to 20 days"] for a in "ABCD")]
    assert extract_tables(_pdf(lambda c: _table(c, rows, columns=(60, 260, 420)))).tables == []


def test_table_of_contents_is_refused():
    def draw(c):
        _text(c, 60, 118, "Table of contents")
        _table(c, [["Acronyms", "IV"], ["Background", "2"], ["Method", "5"], ["Overview", "8"], ["Annex", "12"]])

    _assert_refused(_pdf(draw), "table of contents")


def test_sentence_beside_a_chart_axis_is_refused():
    rows = [["The highest levels of", "Legend"], ["improvement were reported", "100"], ["in the north and in", "50"]]
    rows.append(["the eastern districts.", "0"])
    _assert_refused(_pdf(lambda c: _table(c, rows)), "running text")


@pytest.mark.parametrize("ruled", [True, False])
@pytest.mark.parametrize("share", ["({}%)", "{}%", "of {}0"])
def test_values_on_two_lines_of_one_cell_are_not_two_rows(share, ruled):
    labels = [
        ("Children treated for", "severe malnutrition"),
        ("Women and girls", "reached with cash"),
        ("Schools supported", "with materials"),
        ("Clinics provided", "with medicines"),
    ]

    def draw(c):
        _table(c, [["Indicator", "Target", "Reached"]], top=120)
        for r, (first, second) in enumerate(labels):
            _table(c, [[first, f"{r + 1},200", f"{r + 1},100"]], top=145 + r * 30)
            _table(c, [[second, share.format(41 + r), share.format(52 + r)]], top=156 + r * 30)
        for r in range(5 if ruled else 0):
            _rule(c, 131 + r * 30)

    assert extract_tables(_pdf(draw)).tables == []


@pytest.mark.parametrize("ruled", [True, False])
def test_group_header_in_its_own_box_is_not_given_to_the_next_column(ruled):
    def right(c, x, y, text):
        _text(c, x - c.stringWidth(text, "Helvetica", 9), y, text)

    def draw(c):
        columns = (240, 310, 380, 450)
        _text(c, 60, 140, "Sector")
        for x, text in zip(columns, ("Baseline", "Target", "Reached", "Reached"), strict=True):
            right(c, x, 140, text)
        _text(c, 318, 122, "2024")
        _text(c, 388, 122, "2025")
        for r, row in enumerate(PLAIN[1:]):
            _text(c, 60, 160 + r * 20, row[0])
            for j, x in enumerate(columns):
                right(c, x, 160 + r * 20, f"{j + 1},{r + 1}00")
        for x in (55, 174, 244, 314, 384, 454):
            c.line(x, HEIGHT - 110, x, HEIGHT - 230)
        for y in (110, 128, 147, 167, 187, 207, 230) if ruled else ():
            _rule(c, y)

    _assert_refused(_pdf(draw), "unclear group header")


@pytest.mark.parametrize("ruled", [True, False])
@pytest.mark.parametrize("wrapped", [{2}, {2, 5}, {0, 3, 6}])
def test_one_cell_with_values_on_two_lines_refuses_the_table(wrapped, ruled):
    def draw(c):
        _table(c, [["Indicator", "Target", "Reached"]], top=120)
        y = 145
        for r, name in enumerate(["Health", "Water", "Food", "Shelter", "Camps", "Schools", "Cash", "Roads"]):
            if ruled:
                _rule(c, y - 13)
            _table(c, [[f"{name} support", f"{r + 1},200", f"{r + 1},100"]], top=y)
            if r in wrapped:
                _table(c, [["in the north", f"({r + 41}%)", f"({r + 31}%)"]], top=y + 11)
                y += 11
            y += 20
        if ruled:
            _rule(c, y - 13)

    _assert_refused(_pdf(draw), "values on two lines")


# --- drawn cells ---

EDGES = (55, 255, 335, 415, 495)


def _box(c, x0, y0, x1, y1, fill=None):
    if fill:
        c.setFillColorRGB(*fill)
    c.rect(x0, HEIGHT - y1, x1 - x0, y1 - y0, fill=int(bool(fill)))
    c.setFillColorRGB(0, 0, 0)


def _cells(c, rows, top=130, pitch=20, edges=EDGES, header_fill=(0.8, 0.9, 1)):
    """One drawn cell per text; ``(text, n)`` is a cell over n columns, None continues the cell above."""
    for r, row in enumerate(rows):
        column = 0
        for cell in row:
            text, width = cell if isinstance(cell, tuple) else (cell, 1)
            y0 = top + r * pitch
            if text is not None:
                deep = 1
                while r + deep < len(rows) and len(rows[r + deep]) == len(row) and rows[r + deep][column] is None:
                    deep += 1
                _box(c, edges[column], y0, edges[column + width], y0 + deep * pitch, None if r else header_fill)
                _text(c, edges[column] + 4, y0 + 13, text)
            column += width


# The label of the last column is far from the numbers, which alignment alone does not accept.
TEXT_BETWEEN = [
    ["Sector", "Target", "Trend", "Reached"],
    ["Health", "12,000", "rising", "9,000"],
    ["Nutrition", "8,500", "stable", "4,250"],
    ["Protection", "3,100", "rising", "2,790"],
]


def test_drawn_cells_with_text_between_values_are_read():
    table = _only_table(_pdf(lambda c: _cells(c, TEXT_BETWEEN)))
    assert [table.header, *table.rows] == TEXT_BETWEEN


def test_drawn_group_header_is_given_to_its_columns():
    rows = [["Sector", ("Reached in 2026", 2), "Trend"], ["", "Women", "Men", ""], *TEXT_BETWEEN[1:]]
    rows[2:] = [[a, b, d, c] for a, b, c, d in rows[2:]]
    table = _only_table(_pdf(lambda c: _cells(c, rows)))
    assert table.header == ["Sector", "Reached in 2026 Women", "Reached in 2026 Men", "Trend"]
    assert table.rows[0] == ["Health", "12,000", "9,000", "rising"]


def test_drawn_title_row_is_the_title():
    def draw(c):
        _box(c, 55, 110, 495, 130)
        _text(c, 59, 123, "Results in the north")
        _cells(c, TEXT_BETWEEN)

    table = _only_table(_pdf(draw))
    assert (table.title, table.header) == ("Results in the north", TEXT_BETWEEN[0])


def test_label_shared_by_drawn_rows_is_repeated():
    edges = (55, 155, 255, 335, 415)
    rows = [
        ["Region", "Test", "Severe", "Simple"],
        ["North", "Rapid", "412", "1,722"],
        [None, "Lab", "109", "162"],
        ["South", "Rapid", "67", "146"],
        [None, "Lab", "0", "3"],
    ]
    table = _only_table(_pdf(lambda c: _cells(c, rows, edges=edges)))
    assert [row[:2] for row in table.rows] == [
        ["North", "Rapid"],
        ["North", "Lab"],
        ["South", "Rapid"],
        ["South", "Lab"],
    ]


def test_drawn_table_without_a_header_is_refused():
    _assert_refused(_pdf(lambda c: _cells(c, TEXT_BETWEEN[1:])), "no header")


def test_page_number_inside_the_last_drawn_cell_is_refused():
    def draw(c):
        _cells(c, TEXT_BETWEEN)
        _text(c, 480, 205, "33")

    _assert_refused(_pdf(draw), "several values in a cell")


def test_columns_without_a_line_between_them_are_refused():
    def draw(c):
        _cells(c, TEXT_BETWEEN)
        for r in range(1, 4):
            _text(c, 200, 143 + 20 * r, f"{r}7")

    _assert_refused(_pdf(draw), "several values in a cell")


def test_text_over_a_drawn_line_is_refused():
    def draw(c):
        _cells(c, TEXT_BETWEEN)
        _text(c, 318, 163, "extraordinary")

    _assert_refused(_pdf(draw), "text crosses a line")


def test_number_beside_drawn_cells_is_refused():
    def draw(c):
        _cells(c, TEXT_BETWEEN)
        for r in range(1, 4):
            _text(c, 505, 143 + 20 * r, f"{r}00")

    _assert_refused(_pdf(draw), "neighbouring column")


OTHER_TABLE = [["Aden", "51", "62", "45"], ["Taiz", "72", "81", "47"], ["Ibb", "93", "10", "90"]]


@pytest.mark.parametrize(
    "header", [["District", "Women", "Men", "Boys"], [("District", 1), ("Women and men", 2), "Boys"]]
)
def test_second_header_inside_a_drawn_table_is_not_a_row(header):
    result = extract_tables(_pdf(lambda c: _cells(c, [*PLAIN[:4], header, *OTHER_TABLE])))
    assert all("Aden" not in [row[0] for row in table.rows] for table in result.tables)


@pytest.mark.parametrize(
    "header",
    [
        ["District", "2025", "Trend", "2026"],
        ["District", "2026", "Trend", "Change"],
        ["District", "2025", "Trend", "Target 2026"],
        ["District", "<5", "5-17", "18+"],
        ["District", "<5", "5-17 years", "18+ years"],
        ["District", "<5", "5 to 17", "Over 18"],
        ["District", "5 - 9", "", "10+"],
    ],
)
@pytest.mark.parametrize("shaded", [True, False])
def test_second_header_of_years_or_ages_is_not_a_row(header, shaded):
    def draw(c):
        _cells(c, TEXT_BETWEEN if header[2] == "Trend" else PLAIN[:4])
        _cells(c, [header, *OTHER_TABLE], top=210, header_fill=(0.8, 0.9, 1) if shaded else None)

    result = extract_tables(_pdf(draw))
    assert all("Aden" not in [row[0] for row in table.rows] for table in result.tables)


@pytest.mark.parametrize("values", [["-", "-", "-"], ["TBD", "new", "planned"]])
def test_first_row_below_an_empty_corner_is_not_part_of_the_header(values):
    rows = [["", *TEXT_BETWEEN[0][1:]], ["Shelter", *values], *TEXT_BETWEEN[1:]]
    _assert_refused(_pdf(lambda c: _cells(c, rows)), "text rows above the numbers")


@pytest.mark.parametrize("rest", ["", "-"])
def test_two_drawn_lists_of_different_length_are_refused(rest):
    rows = [
        ["Origin", "IDPs", "Destination", "Arrivals"],
        ["Aden", "51", "Marib", "95"],
        ["Taiz", "42", "Hajjah", "80"],
    ]
    rows += [["Ibb", "33", "Dhamar", "12"], ["Lahj", "21", rest, rest]]
    _assert_refused(_pdf(lambda c: _cells(c, rows)), "text column between values")


def test_group_header_above_the_drawn_cells_is_refused():
    def draw(c):
        _text(c, 275, 124, "Reached in 2026")
        _cells(c, TEXT_BETWEEN)

    _assert_refused(_pdf(draw), "unclear group header")


def test_shaded_section_name_over_all_columns_is_kept():
    def draw(c):
        _cells(c, TEXT_BETWEEN[:3])
        _box(c, 55, 190, 495, 210, (0.8, 0.9, 1))
        _text(c, 59, 203, "Camps")
        _cells(c, [["Water", "310", "rising", "270"], ["Roads", "4", "rising", "3"]], top=210, header_fill=None)

    assert [row[0] for row in _only_table(_pdf(draw)).rows] == ["Health", "Nutrition", "Camps", "Water", "Roads"]


def test_second_header_in_one_wide_cell_keeps_both_tables():
    def draw(c):
        _cells(c, PLAIN[:4])
        _box(c, 55, 210, 495, 250)
        _table(c, [["District", "Women", "Men", "Boys"]], top=238, columns=(59, 259, 339, 419))
        _cells(c, OTHER_TABLE, top=250, header_fill=None)

    tables = extract_tables(_pdf(draw)).tables
    assert [t.header for t in tables] == [PLAIN[0], ["District", "Women", "Men", "Boys"]]


@pytest.mark.parametrize("top", [105, 115, 125])
def test_text_row_is_not_the_header_when_the_header_stands_above_the_cells(top):
    def draw(c):
        _table(c, TEXT_BETWEEN[:1], top=top, columns=(59, 259, 339, 419))
        _cells(c, [["Shelter", "TBD", "planned", "ongoing"], *TEXT_BETWEEN[1:]], header_fill=None)

    assert extract_tables(_pdf(draw)).tables == []


def test_text_row_below_a_drawn_group_header_is_refused():
    rows = [["Sector", ("Reached", 2), "Share"], ["Shelter", "TBD", "planned", "open"], *PLAIN[1:]]
    _assert_refused(_pdf(lambda c: _cells(c, rows)), "text rows above the numbers")


@pytest.mark.parametrize("lines", [(203, 192, 203), (203, 203, 203), (192, 203, 203)])
def test_two_rows_in_one_drawn_cell_are_refused(lines):
    def draw(c):
        _cells(c, [*PLAIN[:2], ["", "", "", ""], *PLAIN[2:4], ["Water", "5", "4", "80%"]], pitch=30)
        _text(c, 59, 200, "Shelter")
        _text(c, 59, 211, "Education")
        for x, y, text in zip((259, 339, 419), lines, ("8,111", "77", "9%"), strict=True):
            _text(c, x, y + 8, text)

    assert extract_tables(_pdf(draw)).tables == []


def test_two_columns_in_one_drawn_cell_are_refused():
    def draw(c):
        rows = [["Sector", "", "All"], ["Health", "", "9"], ["Food", "", "8"], ["Wash", "", "7"], ["Cash", "", "6"]]
        _cells(c, rows, edges=(55, 255, 415, 495))
        for x, y, text in ((259, 0, "Women"), (359, 0, "Men"), (259, 1, "12"), (359, 2, "13"), (259, 3, "14")):
            _text(c, x, 143 + 20 * y, text)

    assert extract_tables(_pdf(draw)).tables == []


def test_group_header_written_over_a_line_is_refused():
    def draw(c):
        _cells(c, [["Sector", "", "", ""], ["", "Women", "Trend", "Men"], *TEXT_BETWEEN[1:]])
        _text(c, 300, 143, "Reached in 2026")

    assert extract_tables(_pdf(draw)).tables == []


def test_group_header_in_one_of_several_empty_cells_is_refused():
    rows = [["Sector", "", "Reached 2026", ""], ["", "Women", "Girls", "Men"], *PLAIN[1:]]
    _assert_refused(_pdf(lambda c: _cells(c, rows)), "unclear group header")


def test_two_drawn_tables_that_touch_side_by_side_are_refused():
    def draw(c):
        _cells(c, [["Sector", "Target"], ["Health", "12"], ["Food", "13"], ["Wash", "14"]], edges=(55, 150, 230))
        _cells(c, [["District", "Women"], ["Aden", "52"], ["Taiz", "53"], ["Ibb", "54"]], edges=(230, 330, 410))

    _assert_refused(_pdf(draw), "text column between values")


def test_label_and_value_in_one_drawn_cell_are_refused():
    _assert_refused(_pdf(lambda c: _cells(c, [*TEXT_BETWEEN, [("Total 55", 2), "new", "7"]])), "merged value")


def test_rows_below_the_drawn_cells_are_kept():
    def draw(c):
        _cells(c, PLAIN[:4])
        _table(c, [["Water", "700", "600", "86%"], ["Cash", "300", "200", "67%"]], top=223, columns=(59, 259, 339, 419))

    assert [row[0] for row in _only_table(_pdf(draw)).rows][-2:] == ["Water", "Cash"]


@pytest.mark.parametrize("grid", [(250, 175), (120, 80)])
def test_page_full_of_lines_is_not_searched_for_cells(grid, monkeypatch):
    monkeypatch.setattr("pdfplumber.page.Page.find_tables", lambda *args: pytest.fail("searched"))

    def draw(c):
        for i in range(grid[0]):
            c.line(10, 10 + 3 * i, 580, 10 + 3 * i)
        for i in range(grid[1]):
            c.line(10 + 3 * i, 5, 10 + 3 * i, 830)

    assert extract_tables(_pdf(draw)).tables == []


@pytest.mark.parametrize("change", ["value", "headers", "columns", "rows"])
def test_two_readings_that_differ_are_refused(change, monkeypatch):
    data = _pdf(lambda c: _cells(c, PLAIN))
    assert _only_table(data).rows == PLAIN[1:]
    read = pdf_tables._read_boxes

    def altered(*args):
        reading = read(*args)
        table = reading.table
        if change == "value":
            table.rows[0][1] = "21,000"
        elif change == "headers":
            table.header[1:3] = table.header[2:0:-1]
        elif change == "columns":
            table.rows = [[a, c, b, d] for a, b, c, d in table.rows]
        else:
            table.rows[:2] = [["Health Nutrition", "x 12", "9,000", "75%"]]
        return reading

    monkeypatch.setattr(pdf_tables, "_read_boxes", altered)
    _assert_refused(data, "readings differ")


# --- row numbers, years, shading and tables that go on over a page break -------


def _footer(c, number):
    _text(c, 60, 700, f"Situation report 12 | {number}")


NUMBERED = [
    ["No.", "District", "Need", "Reached"],
    ["1", "Swat", "30,957", "6,191"],
    ["2", "Dir", "29,310", "5,862"],
    ["3", "Hunza", "16,374", "3,275"],
]


@pytest.mark.parametrize("numbers", [("1", "2", "3"), ("2", "3", "8"), ("1.", "2.", "3.")])
def test_a_column_that_counts_the_rows_is_left_out(numbers):
    rows = [NUMBERED[0], *([n, *row[1:]] for n, row in zip(numbers, NUMBERED[1:], strict=True))]
    rows.append([("Total", 2), "76,641", "15,328"])
    table = _only_table(_pdf(lambda c: _cells(c, rows, edges=(55, 95, 255, 375, 495))))
    assert table.header == NUMBERED[0][1:]
    assert table.rows == [*(row[1:] for row in NUMBERED[1:]), ["Total", "76,641", "15,328"]]


@pytest.mark.parametrize(
    ("header", "numbers"),
    [("Round", ("1", "2", "3")), ("No.", ("3", "1", "2")), ("No.", ("400", "500", "1,200"))],
)
def test_a_first_column_with_a_meaning_is_not_dropped(header, numbers):
    rows = [[header, *NUMBERED[0][1:]], *([n, *row[1:]] for n, row in zip(numbers, NUMBERED[1:], strict=True))]
    assert extract_tables(_pdf(lambda c: _cells(c, rows, edges=(55, 95, 255, 375, 495)))).tables == []


def test_a_total_named_only_in_the_number_column_is_refused():
    rows = [*NUMBERED, ["Total", "", "76,641", "15,328"]]
    assert extract_tables(_pdf(lambda c: _cells(c, rows, edges=(55, 95, 255, 375, 495)))).tables == []


YEARS = [
    ["Year", "Affected", "Displaced"],
    ["2024", "3,546", "357"],
    ["2025", "5,593", "696"],
    ["2026*", "5,705", "529"],
]


def test_years_can_name_the_rows():
    table = _only_table(_pdf(lambda c: _cells(c, YEARS)))
    assert (table.header, table.rows) == (YEARS[0], YEARS[1:])


def test_years_under_another_name_are_no_labels():
    rows = [["Target", *YEARS[0][1:]], *YEARS[1:]]
    assert extract_tables(_pdf(lambda c: _cells(c, rows))).tables == []


def test_a_total_without_a_name_in_the_last_row_is_left_out():
    table = _only_table(_pdf(lambda c: _cells(c, [*PLAIN, ["", "", "", "64,800"]])))
    assert table.rows == PLAIN[1:]


REST = [
    ["Shelter", "4,100", "3,900", "95%"],
    ["Protection", "7,300", "2,200", "30%"],
    ["Total", "61,400", "31,100", "51%"],
]


def _two_pages(first, second, below=None, above=None, edges=EDGES, top=60):
    def one(c):
        _cells(c, first, top=560)
        _footer(c, 4)
        if below:
            _text(c, 60, 680, below)

    def two(c):
        if above:
            _text(c, 60, 45, above)
        _cells(c, second, top=top, edges=edges, header_fill=None)
        _footer(c, 5)

    return extract_tables(_pdf(one, two))


@pytest.mark.parametrize("rows_before", [1, 3])
@pytest.mark.parametrize("rows_after", [1, 3])
def test_a_table_goes_on_after_a_page_break(rows_before, rows_after):
    result = _two_pages(PLAIN[: 1 + rows_before], REST[:rows_after])
    found = {t.page: t for t in result.tables}
    assert (1 in found) == (rows_before == 3)  # a single row is not trusted alone
    assert (found[2].header, found[2].rows) == (PLAIN[0], REST[:rows_after])


def test_a_table_goes_on_over_two_page_breaks():
    def page(rows, header, number):
        def draw(c):
            _cells(c, rows, top=600 if header else 60, header_fill=(0.8, 0.9, 1) if header else None)
            _footer(c, number)

        return draw

    result = extract_tables(_pdf(page(PLAIN[:3], True, 1), page(REST, False, 2), page(REST[::-1], False, 3)))
    assert [(t.page, t.header, t.rows) for t in result.tables] == [(2, PLAIN[0], REST), (3, PLAIN[0], REST[::-1])]


@pytest.mark.parametrize(
    "change",
    [
        {"below": "* Figures up to 12 December"},
        {"above": "Table 7: Partners"},
        {"edges": (55, 235, 335, 415, 495)},
        {"edges": (55, 255, 335, 415, 465)},
    ],
)
def test_rows_that_may_belong_to_another_table_get_no_header(change):
    result = _two_pages(PLAIN, REST, **change)
    assert [t.page for t in result.tables] == [1]


def test_rows_of_a_group_get_no_header_after_a_page_break():
    first = [PLAIN[0], [("Camp 5", 4)], *PLAIN[1:4]]
    assert [t.page for t in _two_pages(first, REST).tables] == [1]


def test_a_short_table_alone_is_not_returned():
    assert extract_tables(_pdf(lambda c: _cells(c, PLAIN[:2]))).tables == []


def test_a_value_shared_by_several_rows_is_left_empty():
    rows = [PLAIN[0], ["Health", "12,000", "9,000", "75%"], ["Nutrition", "8,000", "6,100", None], *PLAIN[3:]]
    table = _only_table(_pdf(lambda c: _cells(c, rows)))
    assert table.rows[:2] == [["Health", "12,000", "9,000", ""], ["Nutrition", "8,000", "6,100", ""]]
    assert table.rows[2:] == PLAIN[3:]


def test_a_total_may_be_named_over_several_text_columns():
    rows = [
        ["State", "Locality", "Sites", "People"],
        ["Gezira", "Kamlin", "12", "4,500"],
        [None, "Managil", "14", "1,850"],
        ["White Nile", "Tendalti", "2", "1,010"],
        [("Grand total", 2), "28", "7,360"],
    ]
    table = _only_table(_pdf(lambda c: _cells(c, rows, edges=(55, 175, 295, 375, 495))))
    assert table.rows[1] == ["Gezira", "Managil", "14", "1,850"]
    assert table.rows[-1] == ["Grand total", "", "28", "7,360"]


def test_a_value_between_the_two_lines_of_its_label():
    def draw(c):
        _text(c, 60, 120, "Sector")
        _text(c, 300, 120, "Requirements")
        _text(c, 60, 139, "Health (including public")
        _text(c, 300, 145.4, "5,133,234")
        _text(c, 60, 151.8, "health emergencies)")
        for i, (label, value) in enumerate(
            [("Nutrition", "55,027,251"), ("Education", "8,508,000"), ("Total", "68,668,485")]
        ):
            _text(c, 60, 165.4 + 13.5 * i, label)
            _text(c, 300, 165.4 + 13.5 * i, value)

    assert _only_table(_pdf(draw)).rows[:2] == [
        ["Health (including public health emergencies)", "5,133,234"],
        ["Nutrition", "55,027,251"],
    ]


def test_severity_levels_can_name_the_rows():
    rows = [
        ["Severity", "Townships", "Target"],
        ["2", "10", "-"],
        ["3", "117", "3.6M"],
        ["4", "65", "7.1M"],
        ["Total", "192", "10.7M"],
    ]
    assert _only_table(_pdf(lambda c: _cells(c, rows))).rows == rows[1:]


def test_years_with_a_note_mark_are_a_header():
    rows = [
        ["Cluster", "2024", "2025*", "2026"],
        ["Education", "69", "71", "80"],
        ["Health", "48", "51", "46"],
        ["WASH", "63", "64", "50"],
    ]
    table = _only_table(_pdf(lambda c: _table(c, rows)))
    assert (table.header, table.rows) == (rows[0], rows[1:])


def test_header_of_single_letters_is_refused():
    rows = [["Sector", "n i h C", "h c a e R", "Share"], *PLAIN[1:]]
    _assert_refused(_pdf(lambda c: _cells(c, rows)), "rotated header")


# TEXT_BETWEEN has a text column between its numbers, so only the drawn cells can be read.
def _shaded(c):
    """Word shades a cell, and again every line of text in it."""

    def fill(x0, y0, x1, y1):
        c.setFillColorRGB(*((0.4, 0.6, 1) if y0 < 172 else (0.8, 0.9, 1)))
        c.rect(x0, HEIGHT - y1, x1 - x0, y1 - y0, fill=1, stroke=0)
        c.setFillColorRGB(0, 0, 0)

    for j, lines in enumerate((["Sector"], ["Target", "for 2026"], ["Trend"], ["Reached", "until", "June"])):
        fill(EDGES[j] + 0.3, 130, EDGES[j + 1] - 0.3, 172)
        c.line(EDGES[j], HEIGHT - 130, EDGES[j], HEIGHT - 172)
        for i, text in enumerate(lines):
            fill(EDGES[j] + 5, 130 + 12 * i, EDGES[j + 1] - 5, 142 + 12 * i)
            _text(c, EDGES[j] + 6, 140 + 12 * i, text)
    c.line(EDGES[-1], HEIGHT - 130, EDGES[-1], HEIGHT - 172)
    for r, row in enumerate(TEXT_BETWEEN[1:]):
        y = 172 + 20 * r
        for j, text in enumerate(row):
            if r != 1:  # every other row
                fill(EDGES[j] + 0.3, y, EDGES[j + 1] - 0.3, y + 20)
                fill(EDGES[j] + 5, y + 1.5, EDGES[j + 1] - 5, y + 18.5)
            _text(c, EDGES[j] + 6, y + 13, text)
        for x in EDGES:
            c.line(x, HEIGHT - y, x, HEIGHT - y - 20)
        _rule(c, y, EDGES[0], EDGES[-1])
    _rule(c, 232, EDGES[0], EDGES[-1])


def test_shading_behind_the_text_is_not_a_cell():
    table = _only_table(_pdf(_shaded))
    assert table.header == ["Sector", "Target for 2026", "Trend", "Reached until June"]
    assert table.rows == TEXT_BETWEEN[1:]


@pytest.mark.parametrize("limit", ["MAX_SHADED_BOXES", "MAX_SHADING_PAIRS"])
def test_a_page_with_very_many_boxes_is_not_searched_for_shading(limit, monkeypatch):
    monkeypatch.setattr(pdf_tables, limit, 3)
    assert extract_tables(_pdf(_shaded)).tables == []


@pytest.mark.parametrize(("corner", "found"), [("", 1), ("Sector", 0)])
def test_only_a_header_with_an_empty_corner_may_look_like_the_rows(corner, found):
    rows = [[corner, *TEXT_BETWEEN[0][1:]], *TEXT_BETWEEN[1:]]
    tables = extract_tables(_pdf(lambda c: _cells(c, rows, header_fill=None))).tables
    assert [(t.header, t.rows) for t in tables] == [(rows[0], rows[1:])] * found


def test_uneven_cell_borders_make_no_extra_rows():
    def draw(c):
        for r, row in enumerate(TEXT_BETWEEN):
            for j, text in enumerate(row):
                y = 130 + r * 20
                _box(c, EDGES[j], y, EDGES[j + 1], y + (16 if r and not j else 20), None if r else (0.8, 0.9, 1))
                _text(c, EDGES[j] + 4, y + 13, text)

    assert _only_table(_pdf(draw)).rows == TEXT_BETWEEN[1:]


def test_a_title_inside_the_table_is_no_group_name():
    def draw(c):
        _box(c, EDGES[0], 130, EDGES[-1], 150, (0.8, 0.9, 1))
        _text(c, 262, 143, "Reach in May")
        _cells(c, TEXT_BETWEEN, top=150)

    table = _only_table(_pdf(draw))
    assert (table.title, table.rows) == ("Reach in May", TEXT_BETWEEN[1:])


def test_a_plain_grid_settles_what_text_below_it_leaves_open():
    def draw(c):
        _cells(c, PLAIN)
        for x, text in ((60, "Source"), (263, "12"), (320, "4")):
            _text(c, x, 243, text)

    result = extract_tables(_pdf(draw))
    assert result.rejected["cell outside columns"] == 1
    assert [t.rows for t in result.tables] == [PLAIN[1:]]


@pytest.mark.parametrize("x", [259, 300])
def test_a_group_name_inside_the_header_cells_is_refused(x):
    def draw(c):
        for j, text in enumerate(("Sector", "Women", "Men", "Share")):
            _box(c, EDGES[j], 130, EDGES[j + 1], 160, (0.8, 0.9, 1))
            _text(c, EDGES[j] + 4, 154, text)
        _text(c, x, 141, "Reached in 2026" if x == 300 else "Reached 2026")
        _cells(c, PLAIN[1:], top=160, header_fill=None)

    assert extract_tables(_pdf(draw)).tables == []


def test_a_group_name_over_a_text_column_is_refused():
    def draw(c):
        for j, text in enumerate(("Sector", "Women", "Trend", "Men")):
            _box(c, EDGES[j], 130, EDGES[j + 1], 160, (0.8, 0.9, 1))
            _text(c, EDGES[j] + 4, 154, text)
        _text(c, 300, 141, "Reached in 2026")
        _cells(c, TEXT_BETWEEN[1:], top=160, header_fill=None)

    _assert_refused(_pdf(draw), "text crosses a line")


def test_a_first_column_of_wrapped_sentences_is_kept():
    rows = [["Activity", "Unit", "Target", "Reached"]]
    texts = ["Households receive emergency", "Children attend learning spaces", "Families receive shelter kits"]
    values = [["Households", "1,200", "900"], ["Children", "800", "300"], ["Families", "44", "20"]]

    def draw(c):
        _cells(c, rows, edges=(55, 215, 335, 415, 495))
        for r, (text, row) in enumerate(zip(texts, values, strict=True)):
            y = 150 + r * 39
            for x, cell in zip((219, 339, 419), row, strict=True):
                _text(c, x, y + 23, cell)
            for i, line in enumerate((text, "to cover the most urgent needs", "during the coming winter")):
                _text(c, 59, y + 10 + 13 * i, line)
            _rule(c, y + 39, 55, 495)

    for table in extract_tables(_pdf(draw)).tables:
        assert table.header[0] == "Activity"


@pytest.mark.parametrize("name", ["Table 8: People in need by district", "Camp 6"])
def test_a_name_above_the_rows_after_a_page_break_starts_something_new(name):
    assert [t.page for t in _two_pages(PLAIN, [[(name, 4)], *REST]).tables] == [1]


def test_headings_that_differ_in_their_numbers_are_no_page_header():
    def page(rows, heading, header):
        def draw(c):
            _text(c, 60, 45, heading)
            _cells(c, rows, top=60, header_fill=(0.8, 0.9, 1) if header else None)

        return draw

    data = _pdf(page(PLAIN, "Table 1: Reached in Camp 5", True), page(REST, "Table 2: Reached in Camp 6", False))
    assert [t.page for t in extract_tables(data).tables] == [1]


def test_a_second_header_after_a_page_break_is_refused():
    def two(c):
        _cells(c, [REST[0], REST[1]], top=60, header_fill=None)
        _cells(c, [["Sector", "Women", "Men", "Share"]], top=100)
        _cells(c, [REST[2]], top=120, header_fill=None)

    result = extract_tables(_pdf(lambda c: _cells(c, PLAIN, top=560), two))
    assert [t.page for t in result.tables] == [1]


def test_text_in_a_number_column_after_a_page_break_is_no_value():
    rows = [["Shelter", "4,100", "3,900", "95%"], ["Camps", "12", "14", "9"]]
    first = [[*row[:3], text] for row, text in zip(PLAIN, ("Trend", "up", "down", "up", "up"), strict=True)]
    assert [t.page for t in _two_pages(first, rows).tables] == [1]


def test_a_row_cut_by_the_page_break_is_no_header():
    rest = [["", "people", "households", "of target"], *REST]
    assert [t.page for t in _two_pages(PLAIN, rest).tables] == [1]


def test_a_value_shared_with_a_row_without_a_name_is_left_empty():
    rows = [*PLAIN, ["Water", "1,000", "900", "7%"], ["", "5", "6", None]]
    table = _only_table(_pdf(lambda c: _cells(c, rows)))
    assert table.rows[-1] == ["Water", "1,000", "900", ""]


def test_a_chart_legend_far_above_the_columns_is_no_group_name():
    def draw(c):
        _text(c, 275, 96, "Funding gap")
        _text(c, 60, 118, "Contributions")
        _table(c, [["", *PLAIN[0][1:]], *PLAIN[1:]], top=132)

    assert _only_table(_pdf(draw)).rows == PLAIN[1:]


def test_a_row_with_the_look_of_the_header_after_a_page_break_is_refused():
    def two(c):
        _cells(c, REST[:1], top=60, header_fill=None)
        _cells(c, [["Age", "18", "59", "60"]], top=80)
        _cells(c, REST[1:], top=100, header_fill=None)

    result = extract_tables(_pdf(lambda c: _cells(c, PLAIN, top=560), two))
    assert [t.page for t in result.tables] == [1]
