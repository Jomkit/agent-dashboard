"""Entrypoint for standalone desktop application (`python3 -m tracker.interfaces.desktop`)."""
import sys

from tracker.interfaces.cli.app import main


if __name__ == "__main__":
    sys.exit(main(["desktop", *sys.argv[1:]]))
