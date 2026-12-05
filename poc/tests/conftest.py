import sys
from pathlib import Path

POC_DIR = str(Path(__file__).resolve().parent.parent)
if POC_DIR not in sys.path:
    sys.path.insert(0, POC_DIR)
