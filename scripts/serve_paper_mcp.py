"""Launch the protected Portfolio Desk stdio MCP entry point."""

from pathlib import Path
import sys


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from robinhood_review.paper_mcp import main


if __name__ == "__main__":
    main()
