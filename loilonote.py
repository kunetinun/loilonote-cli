#!/usr/bin/env python
import sys
from pathlib import Path
if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass
sys.path.insert(0, str(Path(__file__).parent))
from loilonote_cli.cli import cli

if __name__ == "__main__":
    cli()
