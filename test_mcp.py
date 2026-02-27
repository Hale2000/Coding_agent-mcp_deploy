import sys
print("Python version:", sys.version)

try:
    from main import mcp
    print("FastMCP server imported successfully!")
    print("MCP server name:", mcp.name)
except Exception as e:
    print(f"Error: {e}")
    import traceback
    traceback.print_exc()
