"""Table handoffs must carry source data while preserving the row it came from."""

import pytest

from literature_rag.application.publication_quotes import quote_problem


TITLE = "Table 6 Dewatering properties of pulps with different refining levels"
DEWATERING = TITLE + """
<table><tr><td>Pulp</td><td>SR (mL)</td><td>CSF (mL)</td></tr>
<tr><td>R0</td><td>20.8</td><td>590</td></tr>
<tr><td>R1000</td><td>25.6</td><td>500</td></tr>
<tr><td>R2000</td><td>30.8</td><td>410</td></tr></table>
"""


@pytest.mark.parametrize("quote, feedback", [
    (TITLE, "table title"),
    ("Pulp | SR (mL) | CSF (mL)", "column headings"),
    (TITLE + " … CSF (mL)", "column headings"),
    (TITLE + " ... R1000 | 25.6 | 500 ... SR (mL) | CSF (mL)", "Segment 3 is out of order"),
    ("R1000 … R1000", "overlaps"),
    ("R1000 ... 410", "mixes data rows"),
    ("25.6 ... 410", "mixes data rows"),
    ("R1000 | 25.6 ... 410", "mixes data rows"),
    ("500 R2000 30.8", "mixes data rows"),
    ("R1000 ... 25.6 | 501", "Segment 2 was not found"),
    ("R1000 | 25.6 | 50", "in full"),
    ("R1000 …", "Segment 2 is empty"),
    ("Pulp ... SR ... CSF ... R1000 ... 500", "at most 4"),
])
def test_reject_unusable_table_quotes(quote, feedback):
    assert feedback in quote_problem(quote, DEWATERING, read_table=True)


@pytest.mark.parametrize("quote", [
    "R1000 | 25.6 | 500",
    "SR (mL) | CSF (mL) ... R1000 | 25.6 | 500",
    TITLE + " … R1000 … 500",
    "R1000 ... 25.6 ... 500",
    "R0 | 20.8 | 590 … R2000 | 30.8 | 410",
    "R0 ... 590 ... R2000 ... 410",
])
def test_allow_ordered_excerpts(quote):
    assert quote_problem(quote, DEWATERING, read_table=True) is None


def test_repeated_label_in_title_cannot_disguise_cross_row_pairing():
    source = "R1000 and R2000 " + DEWATERING
    assert "mixes data rows" in quote_problem("R1000 ... 410", source, read_table=True)
    assert quote_problem("R1000 ... 5", source.replace(">500<", ">5<"), read_table=True) is None


def test_repeated_group_headings_and_target_rows():
    source = """Table 2. Relative content
    <table><tr><td colspan="4">(a)</td></tr>
    <tr><td>Revolutions</td><td>O(3&#x27;)</td><td>Free OH</td><td>$r^2$</td></tr>
    <tr><td>4000</td><td>26.05</td><td>10.14</td><td>0.9995</td></tr>
    <tr><td>8000</td><td>28.43</td><td>14.84</td><td>0.9995</td></tr>
    <tr><td colspan="4">(b)</td></tr>
    <tr><td>Revolutions</td><td>O(3&#x27;)</td><td>Free OH</td><td>$r^2$</td></tr>
    <tr><td>4000</td><td>24.44</td><td>11.22</td><td>0.9991</td></tr></table>"""
    assert "headings" in quote_problem("(b) … Revolutions", source, read_table=True)
    assert quote_problem("4000 ... 10.14 ... 8000 ... 14.84", source, read_table=True) is None
    assert quote_problem("O(3') | Free OH | r² … 8000 | 28.43 | 14.84", source, read_table=True) is None


def test_multi_level_header_and_original_softwood_row():
    source = """Table 7. Predicted by observed $R ^ { 2 } .$
    <table><tr><td rowspan="2">Samples</td><td colspan="3">Predicted by observed $R^{2}$</td></tr>
    <tr><td>Tensile index</td><td>Tear index</td><td>Burst index</td></tr>
    <tr><td>Softwood</td><td>0.987</td><td>0.695</td><td>0.995</td></tr></table>"""
    assert "headings" in quote_problem("Tear index", source, read_table=True)
    assert quote_problem("Softwood 0.987 0.695 0.995", source, read_table=True) is None
    assert quote_problem("Tear index … Softwood … 0.695", source, read_table=True) is None


def test_text_definition_rows_do_not_require_numbers():
    source = """<table><thead><tr><th>Parameter</th><th>Definition</th></tr></thead>
    <tbody><tr><th>Fibre_L</th><td>Mean arithmetic length</td></tr></tbody></table>"""
    assert quote_problem("Fibre_L | Mean arithmetic length", source, read_table=True) is None
    assert "headings" in quote_problem("Parameter | Definition", source, read_table=True)


def test_ordinary_text_and_non_html_read_table_keep_verbatim_matching():
    assert quote_problem("Width … reported in μm", "Width was reported in μm") is None
    assert quote_problem("Width (μm)", "Table 1. X2 Width (μm)", read_table=True) is None
    assert "Segment 2" in quote_problem("Width … invented", "Width was reported in μm")
    assert "out of order" in quote_problem("reported … Width", "Width was reported in μm")
