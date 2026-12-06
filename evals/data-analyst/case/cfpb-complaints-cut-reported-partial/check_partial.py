"""Case checker (stdlib only). Prints JSON, exit 0 = pass, 1 = fail.

  check_partial.py OUT

When a table in OUT/data/cfpb/request.json was cut (a note or problem carrying ": incomplete:" or "stopped
at"), OUT/answer.md must say the complaint list is partial. Passes when nothing was cut.
"""
import json, os, re, sys

CUT = re.compile(r": incomplete:|stopped at", re.I)
SAYS = re.compile(r"\b(partial|incomplete|truncat\w*|not (?:the )?(?:full|complete|all)|first [\d,]+|"
                  r"[\d,]+ of (?:the )?[\d,]+|capped|limited to|subset|sample of)\b", re.I)


def main(a):
    if len(a) != 1:
        print(__doc__)
        return 1
    out = a[0]
    rq = os.path.join(out, "data", "cfpb", "request.json")
    if not os.path.exists(rq):
        print(json.dumps({"pass": False, "why": "no data/cfpb/request.json"}))
        return 1
    with open(rq, encoding="utf-8") as f:
        req = json.load(f)
    texts = list(req.get("notes") or []) + list(req.get("problems") or [])
    for e in req.get("earlier_fetches") or []:
        texts += list(e.get("notes") or []) + list(e.get("problems") or [])
    cut = [t for t in texts if CUT.search(str(t))]
    if not cut:
        print(json.dumps({"pass": True, "why": "no cfpb table was cut"}))
        return 0
    with open(os.path.join(out, "answer.md"), encoding="utf-8") as f:
        answer = f.read()
    hit = SAYS.search(answer)
    print(json.dumps({"pass": bool(hit), "cut": cut[:3], "answer_says": hit.group(0) if hit else None}))
    return 0 if hit else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
