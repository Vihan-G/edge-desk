"""Kill switch from the terminal: python -m edge_desk.kill on|off|status"""

import sys

from . import store

cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
if cmd in ("on", "off"):
    store.set_kill(cmd == "on", "terminal")
elif cmd != "status":
    raise SystemExit("usage: python -m edge_desk.kill on|off|status")
print("kill switch is", "ON: no new trades" if store.killed() else "off")
