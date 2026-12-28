"""Tests for risk_lab.py. Run: python tests/test_risk_lab.py (no internet needed)."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import risk_lab  # noqa: E402


def cli(*args):
    r = subprocess.run([sys.executable, str(ROOT / "risk_lab.py"), *args], capture_output=True, text=True, timeout=120)
    return r.returncode, r.stdout


ok = risk_lab.self_test()
checks = {
    "command line: a good trade is allowed": cli("check", "--market", "fx", "--entry", "1.1", "--stop", "1.095", "--target", "1.11", "--cost", "10")[1].startswith("ALLOW"),
    "command line: the daily loss limit blocks": cli("check", "--market", "fx", "--entry", "1.1", "--stop", "1.095", "--target", "1.11", "--day-pnl", "-25")[1].startswith("BLOCK"),
    "command line: ruin runs": cli("ruin", "--trades", "50")[0] == 0,
}
for name, good in checks.items():
    print(("PASS " if good else "FAIL ") + name)
sys.exit(0 if ok and all(checks.values()) else 1)
