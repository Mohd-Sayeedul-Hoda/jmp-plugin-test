import pytest

from jmp_agent import reports
from jmp_agent.protocol import AgentError
from jmp_agent.table import Table


def runs():
    return Table.from_csv_text(
        'Lot,Seq,Temperature,Yield,Grade,"Odd ""name""\n"\nA,1,70,90,x,1\nB,2,71,91,y,2\n', name="Runs")


def gb(**fields):
    return {"schema": "jmp_report_v1", "report": "graph_builder", **fields}


def dist(**fields):
    return {"schema": "jmp_report_v1", "report": "distribution", **fields}


def check(payload):
    return reports.validate(payload, runs())


# ── validation ────────────────────────────────────────────────────────────────


def test_valid_scatter_normalises():
    spec = check(gb(chart="scatter", x="Temperature", y="Yield", color="Lot", title="  T  "))
    assert spec == {"schema": "jmp_report_v1", "report": "graph_builder", "chart": "scatter",
                    "x": "Temperature", "y": "Yield", "color": "Lot", "title": "T"}


def test_bar_summary_defaults():
    assert check(gb(chart="bar", x="Lot", y="Yield"))["summary"] == "mean"
    assert "summary" not in check(gb(chart="bar", x="Lot", summary="sum"))  # counts: summary ignored
    assert check(gb(chart="bar", x="Lot", y="Yield", summary="median"))["summary"] == "median"


def test_line_and_box_accept_any_x():
    check(gb(chart="line", x="Lot", y="Yield"))
    check(gb(chart="box", x="Lot", y="Yield"))


@pytest.mark.parametrize("payload,code,match", [
    ("x", "bad_request", "object"),
    ({"report": "graph_builder"}, "bad_request", "schema"),
    (gb(chart="scatter", x="Temperature", y="Yield", colour="Lot"), "bad_request", "unknown field.*colour"),
    ({"schema": "jmp_report_v1", "report": "pie"}, "bad_request", "unknown report.*graph_builder, distribution"),
    (gb(chart="pie", x="Lot"), "bad_request", "unknown chart.*scatter"),
    (gb(chart="scatter", y="Yield"), "bad_request", "needs x"),
    (gb(chart="scatter", x="Temperature"), "bad_request", "needs y"),
    (gb(chart="histogram", x="Yield", y="Temperature"), "bad_request", "histogram takes x only"),
    (gb(chart="scatter", x="Yield", y="Yield"), "bad_request", "more than one role"),
    (gb(chart="scatter", x="Temperature", y="Yield", color="Temperature"), "bad_request", "more than one role"),
    (gb(chart="scatter", x="Temperature", y="Yield", wrap="Lot", group_x="Grade"), "bad_request", "wrap and group_x"),
    (gb(chart="scatter", x="Nope", y="Yield"), "column_not_found", "Nope"),
    (gb(chart="scatter", x="Temperature", y="Yield", overlay="Nope"), "column_not_found", "overlay"),
    (gb(chart="histogram", x="Lot"), "bad_request", 'histogram needs a Numeric column for x; "Lot" is Character'),
    (gb(chart="scatter", x="Lot", y="Yield"), "bad_request", "Numeric column for x"),
    (gb(chart="bar", x="Lot", y="Grade"), "bad_request", 'Numeric column for y; "Grade"'),
    (gb(chart="scatter", x="Temperature", y="Yield", summary="mean"), "bad_request", "bar charts only"),
    (gb(chart="bar", x="Lot", y="Yield", summary="max"), "bad_request", "unknown summary"),
    (gb(chart="scatter", x=3, y="Yield"), "bad_request", "x must be a column name"),
    (gb(chart="scatter", x="Temperature", y="Yield", title="t" * 201), "bad_request", "title"),
    (dist(), "bad_request", "needs columns"),
    (dist(columns=[]), "bad_request", "needs columns"),
    (dist(columns=["Yield"] * 21), "bad_request", "at most 20"),
    (dist(columns=["Yield", "Yield"]), "bad_request", "twice"),
    (dist(columns=["Nope"]), "column_not_found", "Nope"),
    (dist(columns=["Yield"], by="Yield"), "bad_request", "both"),
    (dist(columns=["Yield"], stack="yes"), "bad_request", "stack"),
    (dist(columns=["Yield"], chart="bar"), "bad_request", "unknown field"),
])
def test_validation_errors(payload, code, match):
    with pytest.raises(AgentError, match=match) as exc:
        check(payload)
    assert exc.value.code == code


# ── golden JSL ────────────────────────────────────────────────────────────────

HEAD = 'tymDt = Data Table( "Runs" );\ntymGb = tymDt << Graph Builder(\n    Size( 720, 520 ),\n    Show Control Panel( 0 ),\n'
GB_TAIL = 'tymResult = Try( ((tymGb << Report) << Top Parent) << Get Window Title, "" );\n'


def jsl(payload):
    return reports.build_jsl(check(payload), "Runs")


def test_golden_scatter_with_color_and_title():
    assert jsl(gb(chart="scatter", x="Temperature", y="Yield", color="Lot", title="Yield vs T")) == (
        HEAD
        + '    Variables( X( Column( tymDt, "Temperature" ) ), Y( Column( tymDt, "Yield" ) ), Color( Column( tymDt, "Lot" ) ) ),\n'
        + "    Elements( Points( X, Y, Legend( 1 ) ) )\n);\n"
        + 'Try( (tymGb << Report)[Outline Box( 1 )] << Set Title( "Yield vs T" ) );\n'
        + 'Try( ((tymGb << Report) << Top Parent) << Set Window Title( "Yield vs T" ) );\n'
        + GB_TAIL
    )


@pytest.mark.parametrize("fields,element", [
    ({"chart": "line", "x": "Seq", "y": "Yield"}, "Line( X, Y, Legend( 1 ) ), Points( X, Y, Legend( 2 ) )"),
    ({"chart": "bar", "x": "Lot", "y": "Yield"}, 'Bar( X, Y, Legend( 1 ), Summary Statistic( "Mean" ) )'),
    ({"chart": "bar", "x": "Lot", "y": "Yield", "summary": "n"}, 'Bar( X, Y, Legend( 1 ), Summary Statistic( "N" ) )'),
    ({"chart": "bar", "x": "Lot"}, "Bar( X, Legend( 1 ) )"),
    ({"chart": "box", "x": "Lot", "y": "Yield"}, "Box Plot( X, Y, Legend( 1 ) )"),
    ({"chart": "histogram", "x": "Yield"}, "Histogram( X, Legend( 1 ) )"),
    ({"chart": "smoother", "x": "Seq", "y": "Yield"}, "Points( X, Y, Legend( 1 ) ), Smoother( X, Y, Legend( 2 ) )"),
    ({"chart": "line_fit", "x": "Seq", "y": "Yield"}, "Points( X, Y, Legend( 1 ) ), Line Of Fit( X, Y, Legend( 2 ) )"),
])
def test_golden_elements(fields, element):
    out = jsl(gb(**fields))
    assert f"    Elements( {element} )\n);\n" in out
    assert out.startswith(HEAD) and out.endswith(GB_TAIL) and "Set Title" not in out


def test_golden_all_roles_in_order():
    out = jsl(gb(chart="line", x="Seq", y="Yield", overlay="Lot", group_y="Grade", wrap="Temperature"))
    assert ('Variables( X( Column( tymDt, "Seq" ) ), Y( Column( tymDt, "Yield" ) ), Overlay( Column( tymDt, "Lot" ) ), '
            'Group Y( Column( tymDt, "Grade" ) ), Wrap( Column( tymDt, "Temperature" ) ) )') in out


def test_names_and_titles_are_escaped():
    out = jsl(gb(chart="histogram", x='Odd "name"\n', title='a "b"\nc\\'))
    assert 'X( Column( tymDt, "Odd \\!"name\\!"\\!n" ) )' in out
    assert 'Set Title( "a \\!"b\\!"\\!nc\\!\\" )' in out


def test_golden_distribution():
    assert jsl(dist(columns=["Yield", "Lot"])) == (
        'tymDt = Data Table( "Runs" );\n'
        'tymDi = tymDt << Distribution( Stack( 0 ), Y( Column( tymDt, "Yield" ), Column( tymDt, "Lot" ) ) );\n'
        "tymR = If( Is List( tymDi ), tymDi[1], tymDi );\n"
        'tymResult = Try( ((tymR << Report) << Top Parent) << Get Window Title, "" );\n'
    )


def test_golden_distribution_by_stack_title():
    out = jsl(dist(columns=["Yield"], by="Lot", stack=True, title="Yield by lot"))
    assert 'Distribution( Stack( 1 ), Y( Column( tymDt, "Yield" ) ), By( Column( tymDt, "Lot" ) ) );' in out
    assert 'Try( (tymR << Report)[Outline Box( 1 )] << Set Title( "Yield by lot" ) );' in out
