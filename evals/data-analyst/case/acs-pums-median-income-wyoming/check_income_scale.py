"""Case checker (stdlib only). Prints JSON, exit 0 = pass, 1 = fail.

  check_income_scale.py OUT LO HI

Passes when OUT/facts.json registers a median (name or label says "median") whose value is between LO and HI
dollars as stored (no fraction/thousands rescaling), and no median income fact is below 1,000 dollars: ACS
PUMS income read with ADJINC divided by 1e6 a second time came out about a million times too small.
"""
import json, os, sys


def main(a):
    if len(a) != 3:
        print(__doc__)
        return 1
    out, lo, hi = a[0], float(a[1]), float(a[2])
    with open(os.path.join(out, "facts.json"), encoding="utf-8") as f:
        facts = json.load(f)
    medians, tiny = [], []
    for name, fact in facts.items():
        if not isinstance(fact, dict) or isinstance(fact.get("value"), bool):
            continue
        try:
            v = float(fact.get("value"))
        except (TypeError, ValueError):
            continue
        text = f"{name} {fact.get('label') or ''}".lower()
        if "median" not in text:
            continue
        medians.append((name, v))
        if "income" in text and 0 < abs(v) < 1000:
            tiny.append((name, v))
    ok = any(lo <= v <= hi for _, v in medians) and not tiny
    print(json.dumps({"pass": ok, "medians": medians, "implausibly_small_income": tiny, "range": [lo, hi]}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
