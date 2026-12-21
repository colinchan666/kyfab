import sys
from pathlib import Path

PROTOCOL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROTOCOL_ROOT / "scripts"))
