"""auth_store unit tests (temp DB)."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

fd, db = tempfile.mkstemp(suffix=".db")
os.close(fd)
os.environ["FORGECAD_AUTH_DB"] = db
os.environ["FORGECAD_AUTH"] = "1"

import auth_store  # noqa: E402

# re-bind db
auth_store._DEFAULT_DB = Path(db)

ok = total = 0


def check(label, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(f"  [{'OK ' if cond else '!! '}] {label}" + (f" — {detail}" if detail and not cond else ""))


# clean
Path(db).unlink(missing_ok=True)
u = auth_store.create_user("alice", "secret1")
check("create user", u["username"] == "alice")
check("auth ok", auth_store.authenticate("alice", "secret1") is not None)
check("auth bad pw", auth_store.authenticate("alice", "wrong") is None)
user = auth_store.authenticate("alice", "secret1")
tok = auth_store.create_session(user)
check("session", auth_store.session_user(tok)["username"] == "alice")
auth_store.destroy_session(tok)
check("logout", auth_store.session_user(tok) is None)
try:
    auth_store.create_user("alice", "other")
    check("dup rejected", False)
except ValueError:
    check("dup rejected", True)

print(f"\n{ok}/{total} auth checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
