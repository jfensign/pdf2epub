"""MATH stage tests: LaTeX dollar spans -> MathML (spec §7.3)."""

from pdf2epub.mathml import convert_math


def test_inline_formula_converts():
    html = "<p>Energy $E=mc^2$ is famous.</p>"
    out, count = convert_math(html)
    assert count == 1
    assert "<math" in out and "</math>" in out
    assert "$E=" not in out
    assert 'display="inline"' in out


def test_block_formula_with_br_wrappers():
    # Docling 2.157 emits block math as <p>$$<br>\frac{a}{b}<br>$$</p> (probe).
    html = "<p>$$<br>\\frac{a}{b}<br>$$</p>"
    out, count = convert_math(html)
    assert count == 1
    assert 'display="block"' in out
    assert "mfrac" in out
    assert "$" not in out


def test_multiple_spans_counted():
    html = "<p>$x_1$ and $x_2$ plus $$y^2$$</p>"
    out, count = convert_math(html)
    assert count == 3
    assert out.count("<math") == 3


def test_currency_left_literal():
    html = "<p>It costs $5 and $100 total.</p>"
    out, count = convert_math(html)
    assert count == 0
    assert out == html


def test_dollar_digit_amounts_left_literal():
    html = "<p>Prices of $1,000$ and $2,500$ were quoted.</p>"
    out, count = convert_math(html)
    assert count == 0
    assert out == html


def test_escaped_dollar_not_a_span():
    html = "<p>He paid \\$5 in cash.</p>"
    out, count = convert_math(html)
    assert count == 0
    assert out == html


def test_invalid_latex_stays_literal():
    html = "<p>Broken $\\alpha_$ formula.</p>"
    out, count = convert_math(html)
    assert count == 0
    assert "$\\alpha_$" in out


def test_span_crossing_markup_untouched():
    html = "<p>$x <b>y</b>$</p>"
    out, count = convert_math(html)
    assert count == 0
    assert out == html


def test_code_and_math_regions_protected():
    html = "<p><code>$x^2$</code> and <pre>$y^2$</pre></p>"
    out, count = convert_math(html)
    assert count == 0
    assert "<code>$x^2$</code>" in out
    assert "<pre>$y^2$</pre>" in out


def test_existing_mathml_not_double_converted():
    math = '<math xmlns="http://www.w3.org/1998/Math/MathML"><mi>x</mi></math>'
    html = f"<p>{math} $y^2$</p>"
    out, count = convert_math(html)
    assert count == 1
    assert out.count("<math") == 2


def test_html_entities_unescaped_for_latex():
    html = "<p>$a &lt; b$</p>"
    out, count = convert_math(html)
    assert count == 1
    assert "&lt;" not in out.split("<math", 1)[1].split("</math>")[0].replace("&#x0003C;", "")
    assert "3C" in out or "lt" in out


def test_bare_ampersand_escaped_in_output():
    html = "<p>$a &amp; b$</p>"
    out, count = convert_math(html)
    assert count == 1
    math_body = out.split("<math", 1)[1]
    assert " & " not in math_body  # no raw ampersand survives
    assert "&amp;" in math_body or "#x" in math_body or "#38" in math_body


def test_greek_and_operators_converted():
    html = "<p>Let $\\sigma_i^2 + \\epsilon$ vary.</p>"
    out, count = convert_math(html)
    assert count == 1
    assert "msubsup" in out or "msub" in out
