#!/usr/bin/env python
"""data-analyst: one command line for every source pack.

Find sources
  python fetch.py --sources [--json]                  # every pack: id, title, key, depth, domains
  python fetch.py --route "real wages of federal workers since 2015"   # which packs answer this?
  python fetch.py --key-proxy-setup [--json]          # per key: hosts and placement for a cloud network secret

One source (spec.json format: the pack's source.md)
  python fetch.py --source <id> <out>/spec.json --out <out> --check          # pre-flight: which route works here?
  python fetch.py --source <id> <out>/spec.json --out <out>                  # download + package into <out>/data/<id>/
  python fetch.py --source <id> <out>/spec.json --out <out> --manual-bundle  # links + scripts for another computer
  python fetch.py --source <id> <out>/spec.json --out <out> --ingest [FILES] # package files the user downloaded
                                                                             # FILES: the uploaded files or their folder
  python fetch.py --source <id> --endpoints | --search "words" | --ping
  python fetch.py --source <id> --policy           # that pack's policy.json (clarify, notices, limits); any pack
  Deep packs (ipums, bls, fred, bea, treasury, opm) take their own options: --source <id> --help.

Several sources for one question (plan.json: {"description", "sources": [{"source": id, "spec": {...} | "file"}]})
  python fetch.py --plan <out>/plan.json --out <out> --check     # every source's route, one combined answer
  python fetch.py --plan <out>/plan.json --out <out>             # fetch every source that has a working route
  python fetch.py --plan <out>/plan.json --out <out> --ingest [FILES]
When some sources need manual download, --check writes ONE bundle covering all of them, so the user is
asked once. Every --check that does not fail (a route other than fix_spec or report_error; for a deep pack,
exit code 0 or no exit) is recorded in <out>/specs/checked.json; a fetch of a spec with no such check says so
(check_reminder).

Hand-off (data-only replies; the route and date lines of any product)
  python fetch.py --handoff --out <out>    # per source: files, rows, route, retrieval date, preview, as Markdown

References (decisions.json "opened": true is accepted only for a page saved this way)
  python fetch.py --cite <url> --id <ref id> --out <out> [--from-file <text your fetch tool returned>]

Common options: --env local|ssh|cloud|sandbox (override the guess), --force (download again), --no-cache,
--key-proxy auto|all|VAR[,VAR...]|env (keys the cloud network proxy attaches as network secrets; sets
DATA_ANALYST_KEY_PROXY for the run; default env: every key is looked up on this machine; auto, in a cloud
session: a key not on this machine goes to the API without a key so a network secret is used if there is one,
and when refused the pack's keyless route is taken).
Exit codes: 0 ok; 2 source or spec error; 3 unexpected error or missing dependency; 4 blocked (follow the
printed route). Never invent data when a source cannot be reached: follow the route.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import runpy
import re
import subprocess
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
import sys

sys.dont_write_bytecode = True  # never write __pycache__ into the skill folder (read-only in some environments)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from core import generic_rest as gr  # noqa: E402
from core import cite, handoff  # noqa: E402
from core import manual, package, packfiles, packs, routes  # noqa: E402
from core import policy as pol  # noqa: E402
from core.env import detect_environment  # noqa: E402
from core.http import SOURCES, DataError  # noqa: E402
from core import keys  # noqa: E402
from core.keys import find_auth_key, redact  # noqa: E402

HERE = os.path.abspath(__file__)
PARALLEL = 4                                    # sources checked or fetched at once in a plan
READY_ROUTES = ("api", "api_keyless", "bulk", "reuse_existing")
FAILED_CHECK = ("fix_spec", "report_error")      # a check with these routes does not count as done


def emit(obj, code: int = 0):
    print(redact(json.dumps(obj, indent=2, default=str)))
    sys.exit(code)


def load_spec(path: str) -> dict:
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        emit({"status": "error", "kind": "spec", "message": f"cannot read {path}: {e}"}, routes.EXIT_SPEC)


def expand_spec(spec: dict, path: str) -> dict:
    """for_each requests (standard packs) as one request per value; see core.generic_rest.expand_for_each."""
    if not any(r.get("for_each") for r in spec.get("requests") or [] if isinstance(r, dict)):
        return spec
    try:
        return gr.expand_for_each(spec, os.path.dirname(os.path.abspath(path)))
    except DataError as e:
        emit({"status": "error", "kind": "spec", "message": str(e)}, routes.EXIT_SPEC)


# ---------------------------------------------------------------------- --check records
def _spec_key(spec_path: str) -> str | None:
    try:
        with open(spec_path, encoding="utf-8-sig") as f:
            return hashlib.sha256(json.dumps(json.load(f), sort_keys=True).encode()).hexdigest()[:16]
    except (OSError, ValueError):
        return None


def _checked_file(out: str) -> str:
    return os.path.join(os.path.abspath(out), "specs", "checked.json")


def record_check(out: str, source: str, spec_path: str) -> None:
    """Remember that this spec (by content) was route-checked for this source, so a fetch can tell."""
    key = _spec_key(spec_path)
    if not key or not out:
        return
    p = _checked_file(out)
    try:
        with open(p, encoding="utf-8") as f:
            done = json.load(f)
    except (OSError, ValueError):
        done = {}
    if key not in done.setdefault(source, []):
        done[source].append(key)
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(done, f, indent=1)
        except OSError:
            pass


def check_reminder(out: str, source: str, spec_path: str) -> str | None:
    """A note when this exact spec was fetched without a --check (a new or edited spec skips the spec checks and
    the keyless or manual route the check would have offered)."""
    key = _spec_key(spec_path)
    try:
        with open(_checked_file(out), encoding="utf-8") as f:
            done = json.load(f)
    except (OSError, ValueError):
        done = {}
    if not key or key in done.get(source, []):
        return None
    return (f"{source}: this spec ({os.path.basename(spec_path)}) was fetched without --check. Run --check after "
            "every new or edited spec, before fetching: it catches spec errors and finds the keyless or manual route "
            "when the API cannot be used.")


def handoff_next(out: str) -> str:
    """The printed next step after a fetch: the hand-off command for data-only replies, and the re-check rule."""
    return (f"Data only: send the hand-off that `python {HERE} --handoff --out {out}` prints. A spec you edit "
            "needs --check again before the next fetch.")


# ---------------------------------------------------------------------- listing and routing
def list_sources(as_json: bool):
    rows = []
    for p in packs.all_packs():
        P = p.policy
        probs = pol.validate(P, p.dir)
        rows.append({"id": p.id, "title": P["title"], "agency": P["agency"], "depth": P["depth"],
                     "key": P["auth"]["required"], "key_env": P["auth"].get("env"),
                     "key_mode": keys.key_mode(P["auth"]) if P["auth"].get("env") else None,
                     "domains": P["domains"],
                     "cli": "own (deep pack)" if p.deep_cli else "generic", "policy_ok": not probs})
    if as_json:
        emit(rows)
    for r in rows:
        key = f"key {r['key']}" + (f" ({r['key_env']}{'' if r['key_mode'] == 'env' else ', ' + r['key_mode']})"
                                   if r["key_env"] else "")
        print(f"{r['id']:<20} {r['depth']:<8} {key:<38} {r['title']}")
    sys.exit(0)


def secret_form(auth: dict) -> dict:
    """What a network secret for this auth block looks like in the Add secret form, or why there is none."""
    default = {"query": "api_key", "header": "X-Api-Key", "body": "registrationkey"}.get(auth.get("placement"), "")
    if auth.get("placement") == "header":
        return {"secret_type": "Bearer", "header": auth.get("param") or default,
                "prefix": (auth.get("prefix") or "").strip(), "auto": True}
    if auth.get("proxy_header"):
        return {"secret_type": "Bearer", "header": auth["proxy_header"], "prefix": "", "auto": True}
    hv = keys.header_variant(auth)
    if hv:                                          # FRED: only v2 takes a header; v1 keeps the key in the URL
        name, v = hv
        return {"secret_type": "Bearer", "header": v["param"], "prefix": (v.get("prefix") or "").strip(),
                "auto": True,
                "note": f"the secret serves only {v.get('serves') or name + ' requests'}; the rest send the key in "
                        f"the URL ({auth.get('param') or default}=), which no network secret can add: set "
                        f"{auth.get('env')} as an environment variable for those"}
    if auth.get("placement") == "body":
        return {"secret_type": "Body parameter", "body_param": auth.get("param") or default, "auto": False,
                "note": f"--key-proxy auto does not use it; name {auth.get('env')} in --key-proxy to use the secret"}
    return {"secret_type": None, "auto": False, "note": f"the key goes in the URL ({auth.get('param') or default}=), "
            "which no network secret can add: set it as an environment variable"}


def key_names() -> set[str]:
    """Every pack key variable (auth.env and alt_env): the names --key-proxy accepts."""
    out = set()
    for p in packs.all_packs():
        a = p.policy["auth"]
        out |= {n.upper() for n in [a.get("env"), *(a.get("alt_env") or [])] if n}
    return out


def key_proxy_setup(as_json: bool):
    """For each key variable: the hosts that take it (auth.key_hosts or the api base host, never link or bulk
    hosts the key must not reach) and the Add secret form fields, or why the key must be an environment variable."""
    groups: dict[tuple, dict] = {}       # DATA_GOV_API_KEY has a header form (most packs) and a URL-only one (fda)
    for p in packs.all_packs():
        a = p.policy["auth"]
        if not a.get("env") or a.get("placement") in (None, "none"):
            continue
        form = secret_form(a)
        e = groups.setdefault((a["env"], json.dumps(form, sort_keys=True)),
                              {"env": a["env"], "mode": keys.key_mode(a), "required": a["required"], **form,
                               "hosts": set(), "sources": []})
        e["hosts"] |= set(pol.key_hosts(p.policy))
        e["sources"].append(p.id)
        if a.get("extra"):
            e["extra"] = sorted((a["extra"] or {}).values())
    rows = [{**e, "hosts": sorted(e["hosts"])} for e in sorted(groups.values(), key=lambda x: (x["env"], x["sources"]))]
    out = {"setting": keys.PROXY_VAR, "value": os.environ.get(keys.PROXY_VAR) or "",
           "note": (f"--key-proxy (or {keys.PROXY_VAR}): 'auto' (cloud sessions) uses a key stored on this machine "
                    "when there is one; otherwise, for keys with a Bearer form below, the request goes without a key "
                    "so a network secret is used if the environment has one, and the pack's keyless route is taken "
                    "when refused. A list of variables (or 'all') always leaves those to the network secret. Unset "
                    "or 'env' (the default) looks every key up on this machine. A network secret is attached to "
                    "every request to its hosts: list only the hosts below, and do not also store that key here. "
                    "Extra values (e.g. AQS_EMAIL) are never proxied: set them as environment variables."),
           "keys": rows}
    if as_json:
        emit(out)
    print(out["note"])
    for e in rows:
        if e["secret_type"] == "Bearer":
            how = f"Secret type Bearer: Header name = {e['header']}, Prefix = {e['prefix'] or '(empty)'}" + (
                f"\n  {e['note']}" if e.get("note") else "")
        elif e["secret_type"]:
            how = f"Secret type {e['secret_type']}: Name = {e['body_param']} ({e['note']})"
        else:
            how = e["note"]
        print(f"\n{e['env']} ({e['mode']}; {', '.join(e['sources'])})\n  allowed websites: "
              f"{', '.join(e['hosts']) or '-'}\n  {how}" +
              (f"\n  also set as environment variables: {', '.join(e['extra'])}" if e.get("extra") else ""))
    sys.exit(0)


# ---------------------------------------------------------------------- standard packs
def std_ping(pack):
    def ping(key):
        if pack.has("ping"):
            return pack.adapter.ping(gr.client_for(pack, key=key))
        api = pack.policy["routes"].get("api", {})
        probe = api.get("probe")
        base = (pack.endpoints or {}).get("base_url") or api.get("base", "")
        host = lambda u: urllib.parse.urlsplit(u or "").netloc
        if host(probe) != host(base):                # never send a key to another host
            return {"auth_ok": True, "kind": "", "detail": "key not checked (the probe is on another host)"}
        try:
            gr.client_for(pack, key=key).get(probe)
            return {"auth_ok": True, "kind": "", "detail": "probe answered"}
        except DataError as e:
            return {"auth_ok": e.kind not in ("auth", "key_missing"), "kind": e.kind, "detail": str(e)}
    return ping


def items_for(pack, spec):
    if pack.has("manual_items"):
        return pack.adapter.manual_items(spec, pack)
    return gr.manual_items(pack, spec) if pack.endpoints else []


def key_only(pack, spec) -> list[str]:
    return pack.adapter.key_only_needs(spec) if pack.has("key_only_needs") else []


def refused(pack, spec) -> dict | None:
    """A second host the spec needs that refuses scripts (the pack's refused_hosts), as a failed route."""
    why = pack.adapter.refused_hosts(spec) if pack.has("refused_hosts") else None
    return {"route": "api", "kind": "blocked", "error": why} if why else None


def spec_problems(pack, spec) -> list[str]:
    if pack.endpoints:
        return gr.check_spec(pack, spec)
    return gr.call_check_spec(pack, spec) if pack.has("check_spec") else []


def std_check(pack, spec, spec_path, out, env, force, failed=None, bundle=True) -> dict:
    """The route check of one standard source (a plan check passes bundle=False: it writes one bundle for all)."""
    return routes.route_check(pack, spec, spec_path, out, env, force=force, key_only_needs=key_only(pack, spec),
                              ping=std_ping(pack), spec_problems=spec_problems(pack, spec),
                              manual_items=(lambda: items_for(pack, spec)) if bundle else None,
                              failed=failed if failed is not None else refused(pack, spec),
                              keyless_files=(lambda: pack.adapter.keyless_files(spec, pack))
                              if pack.has("keyless_files") else None)


def std_fetch(pack, spec, spec_path, out, env, force, route_name="api") -> dict:
    ex = package.existing(out, pack.id, gr.collapse_for_each(spec))
    if ex and ex["matches"] and ex["complete"] and not ex["problems"] and not force:
        return {"status": "ok", "route": "reuse_existing", "data_dir": ex["path"], "retrieved": ex["retrieved"]}
    n0 = len(SOURCES)
    try:
        if pack.has("fetch"):
            tables, notes = pack.adapter.fetch(spec, pack, route_name)
        else:
            tables, notes = gr.fetch(pack, spec)
    except DataError as e:
        a = pack.policy["auth"]
        demo_spent = e.kind == "rate" and a.get("demo_key") and not find_auth_key(a)[0]
        if e.kind in ("network", "key_missing", "auth", "blocked") or demo_spent:
            r = std_check(pack, spec, spec_path, out, env, force,
                          failed={"route": route_name, "kind": e.kind, "error": str(e)})
            r.update(status="blocked", error=str(e), kind=e.kind)
            emit(r, routes.EXIT_BLOCKED)
        emit({"status": "error", "source": pack.id, "kind": e.kind, "message": str(e)}, routes.EXIT_SPEC)
    # a row cap was hit, or a pack marked a table incomplete (a lookup the server did not answer): partial
    truncated = [n for n in notes if "stopped at" in n or gr.INCOMPLETE in n]
    tables, spec = gr.merge_for_each(spec, tables), gr.collapse_for_each(spec)
    res = package.write(out, pack, tables, spec, route=route_name, acquired=route_name,
                        requests=SOURCES[n0:], notes=[n for n in notes if n not in truncated], problems=truncated)
    out_ = {"status": "partial" if truncated else "ok", "source": pack.id, "route": route_name,
            "data_dir": res["data_dir"], "tables": [{k: t[k] for k in ("file", "rows")} for t in res["tables"]],
            "notes": notes, "citation": res["citation"], "read_next": pack.source_md}
    remind = check_reminder(out, pack.id, spec_path)
    if remind:
        out_["check_reminder"] = remind
    out_["next"] = handoff_next(out)
    if truncated:
        out_.update(truncated=truncated, action="These tables are incomplete. Narrow the filter or raise max_rows and "
                    "fetch again (--force); if the cap is the API's own limit, tell the user the result is partial. "
                    "A table marked incomplete after a server error: fetch again (--force) later. "
                    "Never present a truncated table as complete.")
    return out_


def std_ingest(pack, spec, out, paths) -> dict:
    bad = [r.get("name") for r in spec.get("requests") or []
           if not re.fullmatch(r"[A-Za-z0-9_\-]+", str(r.get("name") or ""))]
    if bad:                                # --ingest skips the spec check: the names still become file names
        emit({"status": "error", "source": pack.id, "route": "fix_spec",
              "message": f"every request needs a name of letters, digits, _ or - (it names the CSV file): {bad!r}"},
             routes.EXIT_SPEC)
    items = items_for(pack, spec)
    if not items:
        emit({"status": "error", "source": pack.id, "message": "this pack has no manual items; see source.md"}, 2)
    found, missing = manual.match_uploads(paths, items)
    if missing:
        emit({"status": "incomplete", "source": pack.id, "missing": missing,
              "message": "Some expected files were not found in the upload; ask the user for them."}, routes.EXIT_BLOCKED)
    # every file is an item's alt_filenames (the agency's keyless file under its published name): the keyless_file route
    alt = {a.lower() for it in items for a in it.get("alt_filenames") or ()}
    route = "keyless_file" if found and all(os.path.basename(p).lower() in alt for p in found.values())         else "manual_download"
    local = manual.copy_in(found, os.path.join(package.data_dir(out, pack.id), "raw"))
    tables = {}
    for r in spec["requests"]:
        files = [p for n, p in local.items() if n.split("#")[0] == r["name"]]
        try:
            if pack.has("parse_upload"):
                tables[r["name"]] = pack.adapter.parse_upload(pack, r, files)
            else:
                tables[r["name"]] = gr.parse_upload(pack, r, files)
        except DataError as e:
            if e.kind == "install_deps":
                emit({"status": "blocked", "source": pack.id, "route": "install_deps", "message": str(e)},
                     routes.EXIT_UNEXPECTED)
            emit({"status": "error", "source": pack.id, "kind": e.kind, "message": str(e)}, routes.EXIT_SPEC)
    tables, spec = gr.merge_for_each(spec, tables), gr.collapse_for_each(spec)
    names = sorted({os.path.basename(p) for p in found.values()})
    note = (f"The agency's keyless files ({', '.join(names)}) were downloaded and ingested, not the API: say so in "
            "the methods; an API-only notice does not apply." if route == "keyless_file" else
            "Files downloaded outside the API route (by the user, or saved from the agency's own site) and ingested: "
            "say where they came from in the methods; an API-only notice applies only if they came from the API.")
    res = package.write(out, pack, tables, spec, route=route, acquired=route, notes=[note])
    return {"status": "ok", "source": pack.id, "route": route, "data_dir": res["data_dir"],
            "tables": [{k: t[k] for k in ("file", "rows")} for t in res["tables"]]}


def run_standard(pack, argv: list[str]):
    ap = argparse.ArgumentParser(prog=f"fetch.py --source {pack.id}")
    ap.add_argument("spec", nargs="?")
    ap.add_argument("--out")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--manual-bundle", action="store_true")
    ap.add_argument("--ingest", nargs="*")
    ap.add_argument("--endpoints", action="store_true")
    ap.add_argument("--search")
    ap.add_argument("--ping", action="store_true")
    ap.add_argument("--env")
    ap.add_argument("--route-override", default="api")
    a = ap.parse_args(argv)
    env = detect_environment(a.env)
    if a.endpoints:
        emit({"source": pack.id, "endpoints": gr.describe_endpoints(pack),
              "catalog": (pack.endpoints or {}).get("catalog", {}), "read": pack.source_md})
    if a.search:
        hits = pack.adapter.search(a.search, pack) if pack.has("search") else gr.search_catalog(pack, a.search)
        emit({"source": pack.id, "query": a.search, "results": hits})
    if a.ping:
        p = std_ping(pack)(None)
        emit({"source": pack.id, **p}, 0 if p["auth_ok"] else routes.EXIT_BLOCKED)
    if not a.spec or not a.out:
        ap.error("spec and --out are required")
    spec = expand_spec(load_spec(a.spec), a.spec)
    if a.check:
        r = std_check(pack, spec, os.path.abspath(a.spec), a.out, env, a.force)
        if r["route"] not in FAILED_CHECK:
            record_check(a.out, pack.id, a.spec)
        emit(r, 0 if r["route"] not in ("report_error", "fix_spec") else routes.EXIT_SPEC)
    if a.dry_run:
        probs = gr.check_spec(pack, spec) if pack.endpoints else []
        emit({"source": pack.id, "problems": probs, "manual_items": items_for(pack, spec)},
             routes.EXIT_SPEC if probs else 0)
    if a.manual_bundle:
        b = manual.write_bundle(a.out, [(pack, items_for(pack, spec))], "requested by the user", specs={pack.id: spec})
        emit({"status": "ok", **b})
    if a.ingest is not None:
        emit(std_ingest(pack, spec, a.out, a.ingest))
    emit(std_fetch(pack, spec, os.path.abspath(a.spec), a.out, env, a.force, a.route_override))


# ---------------------------------------------------------------------- deep packs
def run_deep(pack, argv: list[str]):
    """A deep pack keeps its own command line; it is run in this process with its folder on sys.path."""
    sys.argv = [pack.deep_cli, *argv]
    sys.path.insert(0, pack.dir)
    runpy.run_path(pack.deep_cli, run_name="__main__")


def deep_json(pack, argv: list[str]) -> tuple[int, dict]:
    """Run one source (deep or standard) in a subprocess and parse its JSON."""
    p = subprocess.run([sys.executable, HERE, "--source", pack.id, *argv], capture_output=True, text=True)
    try:
        return p.returncode, json.loads(p.stdout[p.stdout.find("{"):])
    except ValueError:
        return p.returncode, {"status": "error", "source": pack.id, "message": redact((p.stderr or p.stdout)[-800:])}


# ---------------------------------------------------------------------- plans (several sources)
def plan_specs(plan_path: str, out: str) -> list[tuple]:
    plan = load_spec(plan_path)
    os.makedirs(os.path.join(out, "specs"), exist_ok=True)
    res = []
    ids = [s.get("source") for s in plan.get("sources") or []]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:                     # one source = one spec file and one data/<id>/ folder: two entries would overwrite
        emit({"status": "error", "kind": "spec", "message": f"plan.json lists {', '.join(dup)} more than once: merge "
              "those entries into one spec (one spec can hold several requests or series)"}, routes.EXIT_SPEC)
    for s in plan.get("sources") or []:
        pack = packs.load(s["source"])
        spec = s.get("spec")
        if isinstance(spec, str):
            sp = spec if os.path.isabs(spec) else os.path.join(os.path.dirname(os.path.abspath(plan_path)), spec)
            spec = expand_spec(load_spec(sp), sp)
        else:
            sp = os.path.join(out, "specs", f"{pack.id}.json")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump(spec, f, indent=2)
            spec = expand_spec(spec, os.path.join(out, "plan.json"))     # for_each paths: relative to <out>
        res.append((pack, spec, os.path.abspath(sp)))
    if not res:
        emit({"status": "error", "message": "plan.json needs a non-empty \"sources\" list"}, routes.EXIT_SPEC)
    return res


def plan_action(ready: list, blocked: list, bundles: bool) -> str:
    """What to do after a plan check, naming only what this check produced (a bundle only when one was written)."""
    if not blocked:
        return "Run without --check."
    by = {}
    for r in blocked:
        by.setdefault(r.get("route"), []).append(r.get("source"))
    asks = []
    if bundles:
        asks.append("send every bundle together (each one's INSTRUCTIONS.md, .sh and .ps1 download scripts and "
                    "spec.json / plan.json, via your file-sending tool) and give the one command per script for "
                    "their system (user_commands; each script asks for its key with hidden input)")
    if by.get("run_setup"):
        asks.append(f"give the setup command of {', '.join(by['run_setup'])} (need_user next_command) to run in their "
                    "own terminal (never ask for a key in chat), and offer each one's keyless alternative (need_user "
                    "keyless_alternative, e.g. the agency's published file); any such file goes through that source's "
                    "ingest_command")
    if by.get("install_deps"):
        asks.append(f"install the missing package for {', '.join(by['install_deps'])} if the network allows")
    rest = [s for k, v in by.items() if k not in ("run_setup", "install_deps", "fix_spec", "report_error",
                                                    *(("manual_download", "cloud_secret", "cloud_allowlist") if bundles else ()))
            for s in v]
    if rest:
        asks.append(f"for {', '.join(rest)}, follow each one's message in sources")
    text = "Fetch every ready source now (run without --check). " if ready else ""
    if asks:
        text += ("Then ask the user ONCE for everything in need_user: " + "; ".join(asks) + ". After uploads run "
                 "--plan ... --ingest (or --source <id> <spec> --ingest FILES); after setup, rerun --plan ... --check. ")
    if by.get("fix_spec"):
        text += f"Fix the spec of {', '.join(by['fix_spec'])} (its message says what), then rerun --check. "
    if by.get("report_error"):
        text += f"{', '.join(by['report_error'])}: tell the user what the message says and stop for that source. "
    return text.strip()


def run_plan(a):
    out, env = os.path.abspath(a.out), detect_environment(a.env)
    items = plan_specs(a.plan, out)
    extra = (["--force"] if a.force else []) + (["--env", a.env] if a.env else [])
    if a.check:
        def one(item):
            pack, spec, sp = item
            if pack.deep_cli:
                return deep_json(pack, [sp, "--out", out, "--check", *extra])[1]
            # the same check as --source --check (spec problems, refused hosts); one combined bundle is written below
            return std_check(pack, spec, sp, out, env, a.force, bundle=False)
        with ThreadPoolExecutor(max_workers=PARALLEL) as ex:
            results = list(ex.map(one, items))
        for (pack, _, sp), r in zip(items, results):
            if r.get("route") and r["route"] not in FAILED_CHECK:
                record_check(out, pack.id, sp)
        manual_groups = [(pack, items_for(pack, spec)) for (pack, spec, _), r in zip(items, results)
                         if not pack.deep_cli and r.get("route") in ("manual_download", "cloud_secret", "cloud_allowlist")]
        if manual_groups:
            b = manual.write_bundle(out, manual_groups, "some sources cannot be downloaded from here",
                                   specs={pack.id: spec for (pack, spec, _), r in zip(items, results)
                                          if any(g[0] is pack for g in manual_groups)})
        deep_bundles = [r.get("manual_bundle") for r in results
                        if r.get("route") in ("manual_download", "cloud_secret", "cloud_allowlist") and r.get("manual_bundle")]
        routes_seen = {r.get("route") for r in results}
        ready = [r["source"] for r in results if r.get("route") in READY_ROUTES]
        blocked = [r for r in results if r.get("source") not in ready]
        summary = {"status": "plan_check", "environment": env, "sources": results, "ready": ready,
                   "need_user": [{"source": r.get("source"), "route": r.get("route"), "message": r.get("message"),
                                  "next_command": r.get("next_command"),
                                  **{k: r[k] for k in ("keyless_alternative", "keyless_file", "keyless_files", "ingest_command")
                                     if r.get(k)}}
                                 for r in blocked]}
        if manual_groups:
            summary["manual_bundle"] = b["dir"]
            summary["instructions"] = b["instructions"]
            summary.update(download_scripts=b["scripts"], request_spec=b["spec"], user_commands=b["commands"])
        if deep_bundles:
            summary["other_bundles"] = deep_bundles
        summary["action"] = plan_action(ready, blocked, bool(manual_groups or deep_bundles))
        emit(summary, 0 if not routes_seen & {"fix_spec", "report_error"} else routes.EXIT_SPEC)
    def fetch_one(item):
        pack, spec, sp = item
        args = [sp, "--out", out, "--ingest", *a.ingest] if a.ingest is not None else [sp, "--out", out, *extra]
        c, r = deep_json(pack, args)              # every source in its own process: no shared state
        r.setdefault("source", pack.id)
        remind = None if a.ingest is not None else check_reminder(out, pack.id, sp)
        if remind and not r.get("check_reminder"):
            r["check_reminder"] = remind
        return c, r
    with ThreadPoolExecutor(max_workers=PARALLEL) as ex:
        done = list(ex.map(fetch_one, items))
    results = [r for _, r in done]
    code = max(c for c, _ in done)
    emit({"status": "plan_fetch", "results": results,
          "next": "Read each source's source.md caveats, then align units, periods (fiscal vs calendar), "
                  "geography and vintages before joining (see SKILL.md, Combining sources). " + handoff_next(out)}, code)


def key_proxy_problem(value: str, known: set[str] | None = None) -> str | None:
    """Why a --key-proxy / DATA_ANALYST_KEY_PROXY value is not valid (None when it is)."""
    words = [w.strip().upper() for w in value.replace(";", ",").split(",") if w.strip()]
    if any(w.startswith("-") for w in words):
        return f"--key-proxy needs a value, not the option {value!r}"
    known = key_names() if known is None else known
    bad = sorted(w for w in words if w not in keys.PROXY_WORDS and w not in known)
    if bad:
        return (f"--key-proxy: {', '.join(bad)} is not auto, all, env or a key variable of any pack "
                "(fetch.py --key-proxy-setup lists them)")
    return None


def take_global_options(argv: list[str]) -> list[str]:
    """Options that apply to every command, deep packs included (in-process and their subprocesses), so they
    travel as environment variables:
      --key-proxy auto|all|VAR[,VAR...]|env  sets DATA_ANALYST_KEY_PROXY for this run (removed from argv)
      --env local|ssh|cloud|sandbox         also sets DATA_ANALYST_ENV, so key lookup (auto mode) agrees with the
                                            route check (kept in argv for the commands that read it)"""
    out, i = [], 0
    while i < len(argv):
        a = argv[i]
        if a == "--key-proxy" or a.startswith("--key-proxy="):
            if "=" in a:
                v = a.split("=", 1)[1]
            elif i + 1 < len(argv):
                v, i = argv[i + 1], i + 1
            else:
                v = "-"
            problem = key_proxy_problem(v)
            if problem:
                emit({"status": "error", "message": problem}, routes.EXIT_SPEC)
            if v.strip().lower() in ("", "env", "none", "off"):
                os.environ.pop(keys.PROXY_VAR, None)
            else:
                os.environ[keys.PROXY_VAR] = v.strip()
        else:
            if a == "--env" and i + 1 < len(argv):
                os.environ["DATA_ANALYST_ENV"] = argv[i + 1]
            elif a.startswith("--env="):
                os.environ["DATA_ANALYST_ENV"] = a.split("=", 1)[1]
            out.append(a)
        i += 1
    return out


def main():
    argv = take_global_options(sys.argv[1:])
    if "--source" in argv:
        i = argv.index("--source")
        if i + 1 >= len(argv):
            emit({"status": "error", "message": "--source needs a pack id (see --sources)"}, routes.EXIT_SPEC)
        pack = packs.load(argv[i + 1])
        probs = pol.validate(pack.policy, pack.dir)
        if probs:
            emit({"status": "error", "source": pack.id, "message": "policy.json is invalid: " + "; ".join(probs)}, 3)
        rest = argv[:i] + argv[i + 2:]
        if pack.deep_cli:                  # a deep pack's own CLI: record its --check, remind on an unchecked fetch
            spec_arg = next((x for x in rest if x.lower().endswith(".json") and os.path.isfile(x)), None)
            out_arg = next((rest[j + 1] for j, x in enumerate(rest[:-1]) if x == "--out"), None)
            if spec_arg and out_arg and "--check" in rest:
                try:
                    run_deep(pack, rest)
                except SystemExit as e:                # the deep CLI exits 0 unless the check failed
                    if e.code in (0, None):
                        record_check(out_arg, pack.id, spec_arg)
                    raise
                record_check(out_arg, pack.id, spec_arg)   # returned without exiting: no failure signalled
                return None
            elif spec_arg and out_arg and not {"--ingest", "--manual-bundle", "--dry-run", "--help"} & set(rest):
                remind = check_reminder(out_arg, pack.id, spec_arg)
                if remind:
                    print(f"note: {remind}", file=sys.stderr, flush=True)
        if "--clarify" in rest:       # just the open choices and the statements an answer must carry
            P = packfiles.read_json(pack.dir, "policy.json")
            emit({"source": pack.id, "clarify": P.get("clarify") or [], "notices": P.get("notices") or [],
                  "audit_hooks": [{k: v for k, v in h.items() if k in ("id", "kind", "any", "message")
                                   or k.startswith("when")}      # when_route, when_data: when it applies
                                  for h in P.get("audit_hooks") or []]})
        if "--policy" in rest:        # the upload zip bundles every policy.json: read one here, never the bundle
            emit({"source": pack.id, "policy": packfiles.read_json(pack.dir, "policy.json")})
        return run_deep(pack, rest) if pack.deep_cli else run_standard(pack, rest)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sources", action="store_true")
    ap.add_argument("--key-proxy-setup", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--route")
    ap.add_argument("--plan")
    ap.add_argument("--out")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--ingest", nargs="*")
    ap.add_argument("--env")
    ap.add_argument("--handoff", action="store_true")
    ap.add_argument("--cite")
    ap.add_argument("--id")
    ap.add_argument("--from-file")
    a = ap.parse_args(argv)
    if a.cite:
        if not (a.out and a.id):
            ap.error("--cite needs --id (the reference id) and --out")
        r = cite.cite(a.cite, a.id, a.out, a.from_file)
        emit(r, 0 if r["status"] == "ok" else routes.EXIT_BLOCKED)
    if a.handoff:
        if not a.out:
            ap.error("--handoff needs --out")
        emit(handoff.summarize(a.out))
    if a.sources:
        list_sources(a.json)
    if a.key_proxy_setup:
        key_proxy_setup(a.json)
    if a.route:
        emit({"question": a.route, "candidates": packs.route(a.route),
              "next": "Split the question into measures; give each one a source (references/routing.md lists the "
                      "usual pairings); read each chosen pack's source.md; write plan.json for more than one source."})
    if a.plan:
        if not a.out:
            ap.error("--plan needs --out")
        return run_plan(a)
    ap.print_help()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:                      # never leak a key in a traceback
        print(json.dumps({"status": "error", "kind": "unexpected", "message": redact(f"{type(e).__name__}: {e}")}))
        sys.exit(routes.EXIT_UNEXPECTED)
