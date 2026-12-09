#!/usr/bin/env python3
"""Syntax-check every executable inline JavaScript block in both dashboards."""
from html.parser import HTMLParser
from pathlib import Path
import subprocess
import tempfile


class InlineScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.blocks = []
        self.current = None
        self.capture = False

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "script":
            return
        attrs = dict(attrs)
        script_type = (attrs.get("type") or "").lower()
        if "src" not in attrs and script_type in ("", "text/javascript", "application/javascript", "module"):
            self.current = []
            self.capture = True
        else:
            self.current = None
            self.capture = False

    def handle_data(self, data):
        if self.capture and self.current is not None:
            self.current.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "script":
            if self.capture and self.current:
                self.blocks.append("".join(self.current))
            self.current = None
            self.capture = False


def main():
    total = 0
    with tempfile.TemporaryDirectory() as temp:
        for html_file in ("index.html", "mnt-dashboard.html"):
            parser = InlineScripts()
            parser.feed(Path(html_file).read_text(encoding="utf-8"))
            if not parser.blocks:
                raise SystemExit("No inline JavaScript blocks found in " + html_file)
            for index, block in enumerate(parser.blocks, 1):
                path = Path(temp) / f"{Path(html_file).stem}-{index}.js"
                path.write_text(block, encoding="utf-8")
                subprocess.run(["node", "--check", str(path)], check=True)
            total += len(parser.blocks)
            print(f"PASS {html_file}: {len(parser.blocks)} inline JavaScript blocks")
    print(f"PASS total inline JavaScript blocks: {total}")


if __name__ == "__main__":
    main()
