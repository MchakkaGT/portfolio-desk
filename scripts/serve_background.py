"""Launch the reviewed Portfolio Desk background runtime from Windows Task Scheduler."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from robinhood_review.background import main


if __name__ == "__main__":
    main()
