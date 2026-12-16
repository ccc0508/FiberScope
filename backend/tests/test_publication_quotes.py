"""Table handoffs must carry source data while preserving the row it came from."""

import pytest

from literature_rag.application.publication_quotes import entry_quote_problem, quote_problem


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
    # Blocker #2: single-row excerpts must include both row label and target value.
    ("500", "row label"),
    ("25.6 | 500", "row label"),
    ("SR (mL) ... 500", "row label"),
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
    source = "Dewatering of R1000 and R2000 " + DEWATERING
    assert "mixes data rows" in quote_problem("R1000 ... 410", source, read_table=True)
    assert "row label" in quote_problem("Dewatering of R1000 ... 410", source, read_table=True)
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
    assert "row label" in quote_problem("14.84", source, read_table=True)
    assert quote_problem("4000 ... 10.14 ... 8000 ... 14.84", source, read_table=True) is None
    assert quote_problem("O(3') | Free OH | r² … 8000 | 28.43 | 14.84", source, read_table=True) is None
    # Major #3: repeated first-column label in group (b) must backtrack instead of greedily binding group (a).
    assert quote_problem("4000 ... 11.22", source, read_table=True) is None
    assert quote_problem("4000 ... 24.44", source, read_table=True) is None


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
    assert quote_problem("O(3') < 10", "O(3&#x27;) &lt; 10") is None
    assert quote_problem(".", "Width was reported in μm.") is not None
    assert "too short" in quote_problem("a ... b", "alpha and beta")
    assert "Segment 2" in quote_problem("Width … invented", "Width was reported in μm")
    assert "out of order" in quote_problem("reported … Width", "Width was reported in μm")


def test_header_same_text_as_data_cell_backtracks_cleanly():
    matrix = """<table><tr><td>Metric</td><td>Softwood</td><td>Hardwood</td></tr>
    <tr><td>Softwood</td><td>1.00</td><td>0.85</td></tr></table>"""
    assert quote_problem("Softwood ... Softwood | 1.00", matrix, read_table=True) is None

    rev = """<table><tr><td>Sample</td><td>0</td><td>1000</td></tr>
    <tr><td>R0</td><td>0</td><td>5.2</td></tr></table>"""
    assert quote_problem("0 ... R0 | 0", rev, read_table=True) is None


def test_rowspan_group_label_allows_covered_child_row_and_blocks_cross_group_mix():
    source = """Table 1. Fiber length (mm)
    <table><tr><td colspan="2">Recycling times</td><td>0</td><td>1</td><td>3</td><td>5</td></tr>
    <tr><td rowspan="3">Reed Pulp</td><td>Arithmetic mean</td><td>0.30</td><td>0.31</td><td>0.31</td><td>0.30</td></tr>
    <tr><td>Weighted average</td><td>0.59</td><td>0.55</td><td>0.55</td><td>0.56</td></tr>
    <tr><td>Weighted Weighted average</td><td>0.91</td><td>0.84</td><td>0.80</td><td>0.85</td></tr>
    <tr><td rowspan="3">Wood Pulp</td><td>Arithmetic mean</td><td>1.52</td><td>1.49</td><td>1.48</td><td>1.50</td></tr>
    <tr><td>Weighted average</td><td>2.28</td><td>2.25</td><td>2.20</td><td>2.26</td></tr>
    <tr><td>Weighted Weighted average</td><td>0.71</td><td>0.68</td><td>0.71</td><td>0.71</td></tr></table>"""
    assert "headings" in quote_problem("Recycling times | 0 | 1 | 3 | 5", source, read_table=True)
    assert quote_problem("Wood Pulp ... Weighted average | 2.28 | 2.25 | 2.20 | 2.26", source, read_table=True) is None
    assert quote_problem("Weighted average ... 2.26", source, read_table=True) is None
    assert "mixes data rows" in quote_problem("Reed Pulp ... 2.26", source, read_table=True)


def test_latex_unit_parenthesis_spaces_footnotes_and_header_edge_cases():
    # Major #5: inner spaces left by stripping $...$ inside parentheses.
    corr = """Table 5. Correlations
    <table><tr><td rowspan="2">Paper-making properties</td><td colspan="2">Fibre-quality parameters</td></tr>
    <tr><td>Fine content (%)</td><td>Kink index ( $mm^{-1}$ )</td></tr>
    <tr><td>Tear index ( $mN·m^2/g$ )</td><td>-0.277</td><td>0.523</td></tr>
    <tr><td><b>Bulk</b> ( $cm^3/g$ )</td><td>0.12</td><td>0.34</td></tr></table>
    *Correlation is significant at the 0.05 level."""
    assert quote_problem("Tear index (mN·m²/g) | -0.277 | 0.523", corr, read_table=True) is None
    assert quote_problem("Kink index (mm^-1) ... Bulk (cm^3/g) | 0.12 | 0.34", corr, read_table=True) is None
    # Major #7: post-table footnotes allowed with a data row, rejected alone.
    assert quote_problem("Tear index (mN·m²/g) | -0.277 ... Correlation is significant at the 0.05 level.", corr, read_table=True) is None
    assert "table title" in quote_problem("Correlation is significant at the 0.05 level.", corr, read_table=True)

    # Major #6: numeric subheader & blank-corner header & single-cell Properties row must not pass as data.
    ci_table = """<table><tr><td colspan="6">(a)</td></tr>
    <tr><td rowspan="2">Revolutions</td><td colspan="2">CI (%)</td><td colspan="3">Crystallite Size (nm)</td></tr>
    <tr><td> $CI-XI^a$ </td><td> $CI-XA^b$ </td><td>110</td><td>(110)</td><td>(200)</td></tr>
    <tr><td>0</td><td>73.23</td><td>40.46</td><td>3.2</td><td>3.5</td><td>4.5</td></tr></table>"""
    assert "headings" in quote_problem("CI-XI^a | CI-XA^b | 110 | (110) | (200)", ci_table, read_table=True)
    assert quote_problem("0 | 73.23 | 40.46", ci_table, read_table=True) is None

    blank_corner = """<table><tr><td></td><td>0</td><td>1</td><td>2</td></tr>
    <tr><td>Properties</td><td></td><td></td><td></td></tr>
    <tr><td>WRV (g/g)</td><td>2.02</td><td>1.80</td><td>1.65</td></tr></table>"""
    assert "headings" in quote_problem("0 | 1 | 2", blank_corner, read_table=True)
    assert "headings" in quote_problem("Properties", blank_corner, read_table=True)
    assert quote_problem("WRV (g/g) | 2.02 | 1.80 | 1.65", blank_corner, read_table=True) is None

    # Major #6: headerless grouped KV table, span="1" plain text table, and group-banner definition table.
    kv_table = """<table><tr><td rowspan="2">Analysis</td><td>Type</td><td>Nonlinear, implicit</td></tr>
    <tr><td>Convergence criteria</td><td>L2 norm &lt; 10-3</td></tr>
    <tr><td rowspan="2">Network</td><td>Size</td><td>5 mm</td></tr>
    <tr><td>Number of fibers</td><td>5300 to 6300</td></tr></table>"""
    assert quote_problem("Analysis | Type | Nonlinear, implicit", kv_table, read_table=True) is None
    assert quote_problem("Network ... Number of fibers | 5300 to 6300", kv_table, read_table=True) is None

    span1_table = """<table><tr><td colspan="1" rowspan="1">Parameter</td><td colspan="1">Definition</td></tr>
    <tr><td colspan="1">Fibre_L</td><td colspan="1">Mean length</td></tr></table>"""
    assert quote_problem("Fibre_L | Mean length", span1_table, read_table=True) is None

    grouped_defs = """<table><tr><td colspan="2">Morphological Inputs</td></tr>
    <tr><td>Fibre_L</td><td>Mean arithmetic length</td></tr>
    <tr><td>Width</td><td>Mean width (μm)</td></tr></table>"""
    assert quote_problem("Fibre_L | Mean arithmetic length", grouped_defs, read_table=True) is None


def test_multi_table_chunk_literal_cell_ellipsis_and_search_literature_entry_gating():
    # Minor #8: multiple <table> blocks in one chunk remain publishable.
    multi = (
        "Table A<table><tr><td>Sample</td><td>Val</td></tr><tr><td>S1</td><td>10</td></tr></table>"
        "Table B<table><tr><td>Sample</td><td>Val</td></tr><tr><td>S2</td><td>20</td></tr></table>"
    )
    assert quote_problem("S2 | 20", multi, read_table=True) is None
    assert "table title" in quote_problem("Table A", multi, read_table=True)

    # Minor #9: literal '...' inside a data cell must not fail as partial cell.
    dots = "<table><tr><td>Series</td><td>Values</td></tr><tr><td>S1</td><td>1, 2, ..., n</td></tr></table>"
    assert quote_problem("S1 | 1, 2, ..., n", dots, read_table=True) is None

    # Blocker #1: search_literature & read_section entries containing HTML tables gate title-only handoffs
    # while still allowing genuine prose quotes from mixed prose+table entries.
    mixed_entry = {
        "ref": "[1]",
        "text": "The simulator validated structural properties.\n\n" + DEWATERING,
        "locator": {"content_role": "table"},
        "source_chunks": [
            {"kind": "paragraph", "text": "The simulator validated structural properties."},
            {"kind": "table", "text": DEWATERING},
        ],
    }
    assert entry_quote_problem("The simulator validated structural properties.", mixed_entry, tool="search_literature") is None
    assert "table title" in entry_quote_problem(TITLE, mixed_entry, tool="search_literature")
    assert "headings" in entry_quote_problem("SR (mL)", mixed_entry, tool="search_literature")
    assert entry_quote_problem("R1000 | 25.6 | 500", mixed_entry, tool="search_literature") is None

    section_table = {"ref": "[2]", "kind": "table", "text": DEWATERING}
    assert "table title" in entry_quote_problem(TITLE, section_table, tool="read_section")
    assert entry_quote_problem("R1000 | 25.6 | 500", section_table, tool="read_section") is None
