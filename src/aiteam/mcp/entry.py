"""MCP server entry point for PyPI / uvx usage.

Called via: uvx --from ai-team-os ai-team-os-serve
Or:         ai-team-os-serve  (after pip install)
"""


def main() -> None:
    from aiteam.mcp.server import main as serve_stdio

    serve_stdio()


if __name__ == "__main__":
    main()
