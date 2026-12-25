#!/usr/bin/env python3
"""Render docs/manual.md to static/manual.html (self-contained: no external CSS / JS / fonts).

    python tools/build_manual.py            # from services/gui-api; a test fails when the HTML is stale

Heading ids are the markdown ``toc`` slugs (e.g. "4.2 Layers" -> "42-layers"); the GUI's (i) links
point at them, and a test checks that every linked id exists.
"""

from __future__ import annotations

import sys
from pathlib import Path

import markdown

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT.parents[1] / "docs" / "manual.md"
TARGET = ROOT / "static" / "manual.html"

CSS = """
body { font: 15px/1.55 system-ui, sans-serif; max-width: 920px; margin: 0 auto; padding: 16px 24px 60px; color: #222; }
h1 { font-size: 24px; } h2 { font-size: 19px; border-top: 1px solid #ddd; padding-top: 14px; margin-top: 28px; }
h3 { font-size: 16px; }
code { background: #f3f3f3; padding: 1px 4px; border-radius: 3px; font-size: 13px; }
pre { background: #f6f6f6; padding: 10px 12px; overflow-x: auto; border-radius: 4px; }
pre code { background: none; padding: 0; }
table { border-collapse: collapse; margin: 8px 0; }
th, td { border: 1px solid #ddd; padding: 4px 8px; text-align: left; vertical-align: top; font-size: 14px; }
th { background: #f6f6f6; }
blockquote { border-left: 4px solid #e0a030; background: #fff7e6; margin: 10px 0; padding: 6px 12px; }
:target { background: #fff3c4; }
nav.toc { background: #fafafa; border: 1px solid #e4e4e4; padding: 6px 14px; font-size: 14px; }
.back { font-size: 13px; }
"""


def render(text: str) -> str:
    md = markdown.Markdown(extensions=["tables", "fenced_code", "toc"], extension_configs={"toc": {"toc_depth": "2-3"}})
    body = md.convert(text)
    return (
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<title>network-sims manual</title>\n<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        f"<style>{CSS}</style>\n</head>\n<body>\n"
        "<!-- generated from docs/manual.md by services/gui-api/tools/build_manual.py; do not edit -->\n"
        "<p class=\"back\"><a href=\"/\">&larr; back to the map</a></p>\n"
        f"<nav class=\"toc\">{md.toc}</nav>\n{body}\n</body>\n</html>\n"
    )


def main() -> int:
    TARGET.write_text(render(SOURCE.read_text()))
    print(f"wrote {TARGET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
