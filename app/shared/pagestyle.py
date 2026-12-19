"""The CSS every plain-HTML page starts from (/status, /browse, /subscribe and the static export), and
the page and table frames they share."""

from html import escape

PAGE_STYLE: str = """
body { font-family: system-ui, sans-serif; max-width: 720px; margin: 2rem auto; padding: 0 1rem;
       background: #fafafa; color: #222; }
h1 { font-size: 1.3rem; } h2 { font-size: 1rem; }
table { border-collapse: collapse; width: 100%; }
td, th { text-align: left; padding: 0.25rem 0.6rem; border-bottom: 1px solid #ddd; font-size: 0.9rem; }
article { border-bottom: 1px solid #ddd; padding-bottom: 1rem; margin-bottom: 1rem; overflow-wrap: anywhere; }
button { font: inherit; padding: 0.2rem 0.7rem; }
"""


def page(
    title: str, style: str, body: str, *, nav: str = "", heading: str | None = None, head: str = ""
) -> str:
    """A whole page: `title` (escaped) in the tab and, unless `heading` differs, as its <h1>; `nav` (HTML
    links) above the heading, and `head` (HTML) added to the <head>."""
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">{head}
<title>{escape(title)}</title><style>{style}</style></head>
<body>{f"<p>{nav}</p>" if nav else ""}
<h1>{escape(heading or title)}</h1>
{body}
</body></html>"""


def table(headers: list[str], rows: str) -> str:
    """A table with `headers` (escaped) over `rows` (HTML <tr>s), or one row saying "none"."""
    head: str = "".join(f"<th>{escape(h)}</th>" for h in headers)
    return f"<table><tr>{head}</tr>{rows or f'<tr><td colspan="{len(headers)}">none</td></tr>'}</table>"
