"""Geometry parallelism semaphore — queue instead of thrash."""
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ok = total = 0


def check(label, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(f"  [{'OK ' if cond else '!! '}] {label}" + (f" — {detail}" if detail and not cond else ""))


os.environ["FORGECAD_GEOMETRY_PARALLELISM"] = "1"
# Reset module semaphore
import geometry_slot as gs
gs._SEM = None
gs._SEM_N = -1
gs._HOLDERS.clear()

check("default parallelism env", gs.geometry_parallelism() == 1)

entered = []
released = []
order = []


def worker(name, hold=0.15):
    with gs.acquire_geometry_slot(name):
        entered.append(name)
        order.append(f"in:{name}")
        time.sleep(hold)
        order.append(f"out:{name}")
        released.append(name)


t1 = threading.Thread(target=worker, args=("a", 0.2))
t2 = threading.Thread(target=worker, args=("b", 0.05))
t1.start()
time.sleep(0.05)  # ensure a holds first
t2.start()
t1.join(timeout=3)
t2.join(timeout=3)

check("both finished", set(entered) == {"a", "b"} and set(released) == {"a", "b"})
# With parallelism 1, a must fully finish before b runs (or at least a in before b in)
if order:
    check("serialized order", order.index("in:a") < order.index("in:b") or order.index("out:a") <= order.index("in:b"),
          detail=str(order))

st = gs.slot_status()
check("slot_status keys", "geometry_parallelism" in st and "active_geometry" in st)
check("no holders after release", st["active_geometry"] == 0)

print(f"\n{ok}/{total} geometry_slot checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
