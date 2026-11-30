"""Entry point for the praxova-framing-mcp console script."""

from .server import mcp


def main() -> None:
    """Run the MCP server on stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
