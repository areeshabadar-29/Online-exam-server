"""Convert docs/final_report.md to styled docs/final_report.pdf via headless Chrome and verify page count."""

from __future__ import annotations

import base64
import re
import subprocess
import tempfile
from pathlib import Path

import markdown

ROOT = Path(__file__).resolve().parent.parent
MD_PATH = ROOT / "docs" / "final_report.md"
PDF_PATH = ROOT / "docs" / "final_report.pdf"

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]


def _find_browser() -> str:
    for c in CHROME_CANDIDATES:
        if Path(c).exists():
            return c
    raise RuntimeError("Neither Chrome nor Edge executable found for headless PDF export.")


def _inline_local_images(html_body: str, base_dir: Path) -> str:
    def _repl(match: re.Match[str]) -> str:
        src = match.group(1)
        img_path = (base_dir / src).resolve()
        if not img_path.exists():
            return match.group(0)
        b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
        ext = img_path.suffix.lstrip(".").lower() or "png"
        return f'src="data:image/{ext};base64,{b64}"'

    return re.sub(r'src="([^"]+)"', _repl, html_body)


def _format_mermaid_blocks(md_text: str) -> str:
    """Replace mermaid fenced blocks with clean structured ASCII/code callouts for offline PDF determinism."""
    def _repl(m: re.Match[str]) -> str:
        body = m.group(1).strip()
        return f'\n<div class="diagram-box"><pre>{body}</pre></div>\n'

    return re.sub(r"```mermaid\s*\n(.*?)```", _repl, md_text, flags=re.DOTALL)


def count_pdf_pages(pdf_path: Path) -> int:
    raw = pdf_path.read_bytes()
    # Count individual /Type /Page dictionary objects (excluding /Type /Pages)
    pages = re.findall(rb"/Type\s*/Page(?!s)\b", raw)
    return len(pages)


def build_pdf() -> int:
    md_src = MD_PATH.read_text(encoding="utf-8")
    md_src = _format_mermaid_blocks(md_src)
    html_body = markdown.markdown(
        md_src,
        extensions=["tables", "fenced_code", "sane_lists"],
    )
    html_body = _inline_local_images(html_body, MD_PATH.parent)

    full_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Online-Exam Server Final Report — CSC340</title>
<style>
  @page {{
    size: A4;
    margin: 20mm 18mm 20mm 18mm;
  }}
  body {{
    font-family: "Segoe UI", Arial, Helvetica, sans-serif;
    font-size: 10.6pt;
    line-height: 1.52;
    color: #1a202c;
    max-width: 100%;
  }}
  h1 {{
    font-size: 16pt;
    color: #0f2942;
    border-bottom: 2px solid #0f2942;
    padding-bottom: 6px;
    margin-top: 0;
  }}
  h2 {{
    font-size: 12.2pt;
    color: #143d66;
    border-bottom: 1px solid #cbd5e1;
    padding-bottom: 3px;
    margin-top: 14px;
    page-break-after: avoid;
  }}
  h3 {{
    font-size: 10.5pt;
    color: #1e3a5f;
    margin-top: 10px;
    page-break-after: avoid;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    margin: 10px 0 12px 0;
    font-size: 8.8pt;
    page-break-inside: avoid;
  }}
  th, td {{
    border: 1px solid #cbd5e1;
    padding: 4px 6px;
    text-align: left;
  }}
  th {{
    background-color: #f1f5f9;
    color: #0f2942;
    font-weight: 600;
  }}
  tr:nth-child(even) td {{
    background-color: #f8fafc;
  }}
  code {{
    font-family: Consolas, "Courier New", monospace;
    font-size: 8.5pt;
    background: #f1f5f9;
    padding: 1px 3px;
    border-radius: 3px;
  }}
  pre, .diagram-box pre {{
    font-family: Consolas, "Courier New", monospace;
    font-size: 8.2pt;
    background: #f8fafc;
    border: 1px solid #cbd5e1;
    border-left: 3px solid #1e3a5f;
    padding: 7px 9px;
    border-radius: 4px;
    white-space: pre-wrap;
    page-break-inside: avoid;
  }}
  img {{
    display: block;
    max-width: 96%;
    max-height: 270px;
    margin: 10px auto 14px auto;
    border: 1px solid #e2e8f0;
    page-break-inside: avoid;
  }}
  hr {{
    border: none;
    border-top: 1px solid #e2e8f0;
    margin: 10px 0;
  }}
</style>
</head>
<body>
{html_body}
</body>
</html>
"""
    browser = _find_browser()
    with tempfile.NamedTemporaryFile("w", suffix=".html", encoding="utf-8", delete=False) as tf:
        tf.write(full_html)
        html_path = Path(tf.name)
    try:
        subprocess.run(
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--no-pdf-header-footer",
                f"--print-to-pdf={PDF_PATH}",
                html_path.as_uri(),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    finally:
        html_path.unlink(missing_ok=True)

    pages = count_pdf_pages(PDF_PATH)
    size_kb = round(PDF_PATH.stat().st_size / 1024.0, 1)
    print(f"Generated {PDF_PATH} ({size_kb} KB, {pages} pages)")
    return pages


if __name__ == "__main__":
    build_pdf()
