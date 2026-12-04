"""KiCad startup action: run MCP without creating an assistant window."""
from main import main

if __name__ == "__main__":
    main(background=True)
