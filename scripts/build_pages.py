"""Build the GitHub Pages site: copy SRC to DST and add the Telegram web-app script before the first script of index.html.

The page in the repository loads no remote script; this is the only place the Telegram one is added.
Usage: python scripts/build_pages.py SRC DST
"""
import shutil
import sys
from pathlib import Path

TELEGRAM = '<script src="https://telegram.org/js/telegram-web-app.js"></script>'


def build(source, destination):
    source, destination = Path(source), Path(destination)
    shutil.copytree(source, destination, dirs_exist_ok=True)
    index = destination / "index.html"
    page = index.read_text()
    first = page.find("<script")
    if first < 0:
        raise SystemExit(f"{index}: no <script to put the Telegram script before")
    index.write_text(page[:first] + TELEGRAM + page[first:])


def main(argv):
    if len(argv) != 3:
        raise SystemExit("usage: build_pages.py SRC DST")
    build(argv[1], argv[2])


if __name__ == "__main__":
    main(sys.argv)
