"""Launch Spoonfeed's native Qt desktop interface.

Usage: python app.py [DATABASE]

Without DATABASE, Spoonfeed opens the database chosen last time with its
Database button, or ``spoonfeed.db`` in the current directory before any
choice was made.
"""

import sys

from spoonfeed.native import run


if __name__ == "__main__":
    sys.exit(run())
