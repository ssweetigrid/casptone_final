"""billing.estimate_cost unit tests."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import billing  # noqa: E402

ok = total = 0


def check(label, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(f"  [{'OK ' if cond else '!! '}] {label}" + (f" — {detail}" if detail and not cond else ""))


# Force known rates
billing._PRICING_CACHE = {
    "default": {"input_per_mtok": 1.0, "output_per_mtok": 3.0, "cached_per_mtok": 0.1},
    "gemini-2.5-pro": {"input_per_mtok": 1.25, "output_per_mtok": 10.0, "cached_per_mtok": 0.315},
}

r = billing.estimate_cost(1_000_000, 1_000_000, 0, model="default")
check("1M in + 1M out = $4", abs(r["est_cost"] - 4.0) < 1e-6, str(r))

r2 = billing.estimate_cost(1_000_000, 0, 500_000, model="default")
# non-cached 500k * 1 + cached 500k * 0.1 = 0.5 + 0.05 = 0.55
check("cached billed lower", abs(r2["est_cost"] - 0.55) < 1e-6, str(r2))

r3 = billing.usage_from_rlm_result(
    {"prompt_tokens": 1000, "completion_tokens": 500, "cached_tokens": 0},
    model="default",
)
check("usage_from_rlm", r3["total_tokens"] == 1500)

print(f"\n{ok}/{total} billing checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
