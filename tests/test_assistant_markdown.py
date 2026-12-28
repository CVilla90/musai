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


CHART = '{"type":"bar","title":"Outcomes","labels":["Passed"],"datasets":[{"label":"Students","data":[17]}]}'


def test_the_text_around_an_old_chart_keeps_its_format_and_its_escaping():
    """Codex, December 28, 2026: a chart inside an answer turned the paragraphs before it into visible tags."""
    html = str(render_markdown(f"Before **bold** <script>x</script>\n\n```chart\n{CHART}\n```\n\nAfter **bold** <img src=x>\n\n"
                               f"```chart\n{CHART}\n```\n\n- last"))

    assert html.startswith("<p>Before <strong>bold</strong> &lt;script&gt;x&lt;/script&gt;</p>")
    assert "<p>After <strong>bold</strong> &lt;img src=x&gt;</p>" in html and "<li>last</li>" in html
    assert html.count('<details class="assistant-chart"') == 2
    assert "&lt;p&gt;" not in html and "&amp;lt;" not in html and "<script" not in html and "<img" not in html


def test_a_malformed_chart_leaves_the_text_around_it_alone():
    html = str(render_markdown("Before **bold**\n\n```chart\n{<b>not json\n```\n\nAfter **bold**"))

    assert html.count("<strong>bold</strong>") == 2 and "This chart could not be displayed" in html
    assert "&lt;b&gt;not json" in html and "<b>" not in html
