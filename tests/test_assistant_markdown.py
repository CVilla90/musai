"""Assistant replies are readable Markdown, but remain untrusted input."""

from musai.web.markdown import render_markdown


def test_markdown_formats_the_answer_professors_actually_receive():
    html = str(render_markdown(
        "In **3-LED-B**:\n\n* **Passed:** 17 students\n* **Failed:** 6 students"
    ))

    assert "<strong>3-LED-B</strong>" in html
    assert "<ul>" in html
    assert "<strong>Passed:</strong> 17 students" in html


def test_markdown_never_trusts_model_html_or_script_links():
    html = str(render_markdown(
        '<script>alert("grades")</script>\n\n[unsafe](javascript:alert(1))'
    ))

    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    # markdown-it leaves a rejected link as visible text, but never turns it into a clickable
    # href. Keeping the literal source is safer than silently changing the model's answer.
    assert 'href="javascript:' not in html


def test_chart_fence_renders_accessible_svg_and_source_data():
    html = str(render_markdown(
        "```chart\n"
        '{"type":"bar","title":"Parcial 1 outcomes","y_label":"Students",'
        '"labels":["Passed","Failed"],'
        '"datasets":[{"label":"Students","data":[17,6]}]}\n'
        "```"
    ))

    assert '<details class="assistant-chart"' in html
    assert "<svg" in html
    assert "Parcial 1 outcomes" in html
    assert "<summary>Data</summary>" in html
    assert "<td>17</td>" in html


def test_invalid_or_hostile_chart_is_shown_as_escaped_source():
    html = str(render_markdown(
        "```chart\n"
        '{"type":"bar","title":"<img src=x onerror=alert(1)>",'
        '"labels":["Passed"],"datasets":[{"label":"Students","data":[-1]}]}\n'
        "```"
    ))

    assert "This chart could not be displayed" in html
    assert "<img" not in html
    assert "&lt;img" in html
    assert "<svg" not in html
