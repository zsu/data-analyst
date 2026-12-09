"""Core behaviour: key lookup and redaction, policy enforcement, cache rules, budgets, paging, manual bundles."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL = os.path.join(ROOT, "plugins", "data-analyst", "skills", "data-analyst")
sys.path.insert(0, os.path.join(SKILL, "scripts"))
from core import generic_rest as gr  # noqa: E402
from core import keys, manual, package, policy  # noqa: E402
from core.cache import Cache  # noqa: E402
from core.http import Budget, Client, DataError, clean_url  # noqa: E402
from core.packs import Pack  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testkit  # noqa: E402
from testkit import FakeApi  # noqa: E402

FAKE = "abcdef0123456789abcdef0123456789"


def isolated_home(tmp):
    return mock.patch.dict(os.environ, {"HOME": tmp, "USERPROFILE": tmp, "CLAUDE_CONFIG_DIR": os.path.join(tmp, ".claude"),
                                        "DATA_ANALYST_CONFIG_DIR": os.path.join(tmp, ".config", "data-analyst")})


class TestKeys(unittest.TestCase):
    def test_lookup_order(self):
        with tempfile.TemporaryDirectory() as t, isolated_home(t):
            os.environ.pop("X_TEST_KEY", None)
            self.assertEqual(keys.find_key("X_TEST_KEY", "xtest"), (None, None))
            os.makedirs(os.path.join(t, ".xtest"))
            open(os.path.join(t, ".xtest", "api_key"), "w").write("from-home-file\n")
            self.assertEqual(keys.find_key("X_TEST_KEY", "xtest")[0], "from-home-file")
            os.makedirs(os.path.join(t, ".claude"))
            json.dump({"env": {"X_TEST_KEY": "from-settings"}}, open(os.path.join(t, ".claude", "settings.json"), "w"))
            self.assertEqual(keys.find_key("X_TEST_KEY", "xtest")[0], "from-settings")
            # the skill's own keys.json (any assistant) comes before Claude Code's settings.json
            os.makedirs(os.path.join(t, ".config", "data-analyst"))
            json.dump({"env": {"X_TEST_KEY": "from-keys-json"}}, open(keys.config_path(), "w"))
            self.assertEqual(keys.find_key("X_TEST_KEY", "xtest"), ("from-keys-json", f"keys.json ({keys.config_path()})"))
            kf = os.path.join(t, "k.txt")
            open(kf, "w").write("from-file-var")
            with mock.patch.dict(os.environ, {"X_TEST_KEY_FILE": kf}):
                self.assertEqual(keys.find_key("X_TEST_KEY", "xtest")[0], "from-file-var")
                with mock.patch.dict(os.environ, {"X_TEST_KEY": "from-env"}):
                    self.assertEqual(keys.find_key("X_TEST_KEY", "xtest"), ("from-env", "X_TEST_KEY environment variable"))
                    with mock.patch.dict(os.environ, {"DATA_ACCESS_FORCE": "restricted"}):
                        self.assertEqual(keys.find_key("X_TEST_KEY", "xtest"), (None, None))

    def test_redact(self):
        keys.remember(FAKE)
        s = f"https://x.gov/a?api_key={FAKE}&q=1 and {{'registrationkey': '{FAKE}'}} Authorization: Bearer tok123456"
        r = keys.redact(s)
        self.assertNotIn(FAKE, r)
        self.assertNotIn("tok123456", r)
        self.assertIn("q=1", r)
        self.assertNotIn("secret", clean_url("https://x.gov/a?key=secret&b=2", ("key",)))

    def test_redact_leaves_header_prose_alone(self):
        # a manual item's note said "'Authorization: Bearer[REDACTED] header" (the quote was taken for a token)
        prose = "needs your token in an 'Authorization: Bearer' header; send Authorization: Bearer <token>"
        self.assertEqual(keys.redact(prose), prose)
        self.assertEqual(keys.redact("Authorization: Basic dXNlcjpwYXNz"), "Authorization: Basic [REDACTED]")
        self.assertEqual(keys.redact("authorization: abcdef123456"), "authorization: [REDACTED]")


class TestKeyProxy(unittest.TestCase):
    """DATA_ANALYST_KEY_PROXY / --key-proxy: keys a cloud network proxy attaches are never looked up or sent
    from here (docs/pack_contract.md, Proxy mode)."""

    HEADER = {"env": "X_TEST_KEY", "placement": "header", "param": "X-Api-Key"}   # a network secret can add it
    QUERY = {"env": "X_TEST_KEY", "placement": "query", "param": "api_key"}       # it cannot

    def proxy(self, value):
        return mock.patch.dict(os.environ, {keys.PROXY_VAR: value})

    def cloud(self):
        return mock.patch.dict(os.environ, {"DATA_ANALYST_ENV": "cloud"})

    def fetch_module(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("_fetch_cli", os.path.join(SKILL, "scripts", "fetch.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    # ---- the setting
    def test_default_is_env_lookup(self):
        os.environ.pop(keys.PROXY_VAR, None)
        with mock.patch.dict(os.environ, {"X_TEST_KEY": "from-env"}):
            self.assertEqual(keys.find_key("X_TEST_KEY")[0], "from-env")
            self.assertEqual(keys.key_mode(self.HEADER), "env")
        for off in ("", "env", "none"):
            with self.proxy(off):
                self.assertFalse(keys.proxied("X_TEST_KEY"))

    def test_named_or_all_keys_come_from_the_proxy(self):
        with mock.patch.dict(os.environ, {"X_TEST_KEY": "stored-x-value", "Y_TEST_KEY": "y-env"}):
            with self.proxy("x_test_key, OTHER"):
                k, src = keys.find_key("X_TEST_KEY")
                self.assertTrue(keys.is_proxy(k) and k)    # counts as a key for routes and keyed limits
                self.assertEqual(src, keys.PROXY_LABEL)
                self.assertIn("stored-x-value", keys.secret_values())   # a stored copy is still redacted
                self.assertEqual(keys.find_key("Y_TEST_KEY")[0], "y-env")
                self.assertEqual(keys.key_mode(self.QUERY), "proxy")
            with self.proxy("all"):
                self.assertTrue(keys.is_proxy(keys.find_auth_key({"env": "Y_TEST_KEY"})[0]))
                self.assertEqual(keys.find_key("Y_TEST_KEY", proxy=False)[0], "y-env")   # e-mail, User-Agent
                with mock.patch.dict(os.environ, {"DATA_ACCESS_FORCE": "restricted"}):
                    self.assertEqual(keys.find_key("Y_TEST_KEY"), (None, None))
                    self.assertEqual(keys.key_mode({"env": "Y_TEST_KEY"}), "env")

    def test_the_stand_in_can_never_become_text(self):
        keys.remember(keys.PROXY_KEY)
        self.assertEqual(keys.secret_values(), [s for s in keys.secret_values() if isinstance(s, str)])
        self.assertEqual((repr(keys.PROXY_KEY), repr(keys.AUTO_KEY)), ("PROXY_KEY", "AUTO_KEY"))
        for make_text in (str, lambda k: f"{k}", lambda k: "Bearer " + k, lambda k: json.dumps(k)):
            with self.assertRaises(TypeError):
                make_text(keys.PROXY_KEY)
        self.assertTrue(keys.PROXY_KEY and keys.AUTO_KEY)

    # ---- the request
    def test_no_credential_and_no_demo_key_on_the_request(self):
        url = "https://example.gov/x?a=1"
        for auth in ({"env": "T", "placement": "query", "param": "api_key", "demo_key": "DEMO_KEY"},
                     {"env": "T", "placement": "header", "param": "Authorization", "prefix": "Bearer "},
                     {"env": "T", "placement": "body", "param": "registrationkey"}):
            for stand_in in (keys.PROXY_KEY, keys.AUTO_KEY):
                c = Client("https://example.gov", name="t", auth=auth, key=stand_in)
                u, h, b = c._with_key(url, {}, {"seriesid": ["X"]})
                self.assertEqual((u, h, b), (url, {}, {"seriesid": ["X"]}), auth["placement"])
        with mock.patch.dict(os.environ, {"T_EMAIL": "me@example.gov"}), self.proxy("all"):   # extras still go
            c = Client("https://example.gov", name="t", key=keys.PROXY_KEY,
                       auth={"env": "T", "placement": "query", "param": "key", "extra": {"email": "T_EMAIL"}})
            sent = c._with_key(url, {}, None)[0]
            self.assertIn("email=me%40example.gov", sent)
            self.assertNotIn("&key=", sent)

    def test_refused_named_key_says_check_the_secret(self):
        with tempfile.TemporaryDirectory() as t:
            json.dump({"GET https://example.gov/x": {"file": "r.json", "status": 401},
                       "GET https://example.gov/y": {"file": "r.json", "status": 400}},
                      open(os.path.join(t, "index.json"), "w"))
            open(os.path.join(t, "r.json"), "wb").write(b'{"error": "missing key"}')
            auth = {"env": "T_KEY", "required": "required", "placement": "query", "param": "key"}
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}), self.proxy("T_KEY"):
                for path in ("/x", "/y"):
                    with self.assertRaises(DataError) as e:
                        Client("https://example.gov", name="t", retries=0, auth=auth).get(path)
                    self.assertEqual(e.exception.kind, "auth")
                    self.assertIn("network proxy did not attach", str(e.exception))

    def test_refused_named_key_retries_keyless_when_the_pack_allows(self):
        demo = {"env": "T", "required": "optional", "placement": "query", "param": "api_key", "demo_key": "DEMO_KEY"}
        answer = lambda path, headers: (200, b"[1]") if "api_key=DEMO_KEY" in path else (403, b'{"e": 1}')  # noqa: E731
        with FakeApi(answer) as api:                     # no network secret here: only DEMO_KEY gets data
            c = Client(api.base, name="t", retries=0, auth=demo, key=keys.PROXY_KEY)
            self.assertEqual(c.get_json("/x"), [1])
            self.assertEqual([p for p, _ in api.seen], ["/x", "/x?api_key=DEMO_KEY"])
            self.assertIsNone(c.key)
            self.assertEqual(c.get_json("/y"), [1])       # the rest of the run goes keyless at once
            req = Client(api.base, name="t", retries=0, key=keys.PROXY_KEY,
                         auth={**demo, "required": "required", "demo_key": None})
            with self.assertRaises(DataError) as e:       # a required key: no keyless way to retry
                req.get("/z")
            self.assertEqual((e.exception.kind, api.seen[-1][0]), ("auth", "/z"))

    # ---- auto
    def test_auto_applies_only_to_keys_a_network_secret_can_add(self):
        with tempfile.TemporaryDirectory() as t, isolated_home(t), self.proxy("auto"):
            os.environ.pop("X_TEST_KEY", None)
            with mock.patch.dict(os.environ, {"DATA_ANALYST_ENV": "local"}):   # auto means the default here
                self.assertEqual(keys.find_auth_key(self.HEADER), (None, None))
            with self.cloud():
                k, src = keys.find_auth_key(self.HEADER)
                self.assertTrue(keys.is_auto(k))
                self.assertEqual(src, keys.AUTO_LABEL)
                self.assertEqual(keys.key_mode(self.HEADER), "auto")
                self.assertTrue(keys.is_auto(keys.find_auth_key({**self.QUERY, "proxy_header": "X-Api-Key"})[0]))
                self.assertEqual(keys.find_auth_key(self.QUERY), (None, None))     # URL-only: DEMO_KEY as before
                self.assertEqual(keys.find_key("X_TEST_KEY"), (None, None))         # deep packs opt in (auto=True)
                with mock.patch.dict(os.environ, {"X_TEST_KEY": "stored-value"}):  # a stored key wins
                    self.assertEqual(keys.find_auth_key(self.HEADER)[0], "stored-value")
                with mock.patch.dict(os.environ, {"ALT_TEST_KEY": "alt-value"}):   # so does a stored alternative
                    self.assertEqual(keys.find_auth_key({**self.HEADER, "alt_env": ["ALT_TEST_KEY"]})[0], "alt-value")
                with mock.patch.dict(os.environ, {keys.PROXY_VAR: "auto,X_TEST_KEY", "X_TEST_KEY": "stored-value"}):
                    k = keys.find_auth_key(self.QUERY)[0]                          # named: always the proxy
                    self.assertTrue(keys.is_proxy(k) and not keys.is_auto(k))

    def test_auto_leaves_url_key_packs_alone(self):
        # BLS (body), BEA, Census (URL), Treasury's BLS context: no network secret can add their key, so auto
        # keeps the default: BLS v1, DEMO_KEY for EIA. openFDA also reads X-Api-Key, and FRED v2 takes the key in
        # "Authorization: Bearer" (a header variant), so both are auto-capable
        from core import packs
        with tempfile.TemporaryDirectory() as t, isolated_home(t), self.proxy("auto"), self.cloud():
            for v in testkit.KEY_VARS:
                os.environ.pop(v, None)
            for pid in ("eia", "census", "bea", "bls"):
                self.assertEqual(keys.find_auth_key(packs.load(pid).policy["auth"]), (None, None), pid)
            self.assertEqual(keys.find_key("BLS_API_KEY", "bls"), (None, None))   # treasury/context.py
            for pid in ("congress", "regulations", "hud", "ipums", "usgs", "fda", "fred"):
                self.assertTrue(keys.is_auto(keys.find_auth_key(packs.load(pid).policy["auth"])[0]), pid)

    def test_auto_refusal_means_no_key(self):
        demo = {"env": "T_KEY", "required": "optional", "placement": "query", "param": "api_key", "demo_key": "DEMO_KEY"}
        c = Client("https://example.gov", name="t", auth=demo, key=keys.AUTO_KEY)
        self.assertEqual(c.key_source, keys.AUTO_LABEL)
        with tempfile.TemporaryDirectory() as t:
            json.dump({"GET https://example.gov/x": {"file": "r.json", "status": 403}}, open(os.path.join(t, "index.json"), "w"))
            open(os.path.join(t, "r.json"), "wb").write(b'{"error": {"code": "API_KEY_MISSING"}}')
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                with self.assertRaises(DataError) as e:
                    c.get("/x")
        self.assertEqual(e.exception.kind, "key_missing")   # the route check takes the keyless route
        self.assertIn("no network secret", str(e.exception))
        self.assertTrue(keys.is_auto(c.key))                # no demo_key retry inside the client

    def test_auto_route_check(self):
        from core import packs, routes
        refused = lambda k: {"auth_ok": False, "kind": "key_missing", "detail": "HTTP 403"}   # noqa: E731
        with tempfile.TemporaryDirectory() as t, isolated_home(t), self.proxy("auto"), self.cloud(), \
                mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
            for v in testkit.KEY_VARS:
                os.environ.pop(v, None)
            check = lambda pid, ping: routes.route_check(packs.load(pid), {"requests": []},  # noqa: E731
                                                         os.path.join(t, "spec.json"), t, "cloud", ping=ping)
            ok = check("hud", lambda k: {"auth_ok": True, "kind": "ok", "detail": ""})
            self.assertEqual((ok["route"], ok["key_mode"]), ("api", "auto"))
            self.assertIn("network secret for www.huduser.gov was attached", ok["message"])
            r = check("hud", refused)                       # required key, no secret: as if no key at all
            self.assertEqual((r["route"], r["key_ok"], r["key_source"]), ("cloud_secret", None, None))
            self.assertIn("No HUD_USER_TOKEN is set on this machine and no network secret for www.huduser.gov",
                          r["message"])
            self.assertNotIn("rejected", r["message"])
            r = check("congress", refused)                  # optional key: no DEMO_KEY api route in auto mode
            self.assertNotEqual(r["route"], "api")
            self.assertIn("api.congress.gov", r["message"])
            self.assertNotIn("clerk.house.gov", r["message"])

    def test_route_check_messages_offer_what_works(self):
        from core import packs, routes
        with tempfile.TemporaryDirectory() as t, isolated_home(t), mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
            os.environ.pop(keys.PROXY_VAR, None)
            for v in testkit.KEY_VARS:
                os.environ.pop(v, None)
            hud = routes.route_check(packs.load("hud"), {"requests": []}, os.path.join(t, "s.json"), t, "cloud")
            self.assertEqual((hud["route"], hud["key_mode"]), ("cloud_secret", "env"))
            self.assertIn("network secret for www.huduser.gov", hud["message"])
            self.assertIn("--key-proxy auto", hud["message"])
            self.assertEqual(routes.cloud_key_how("FRED_API_KEY"),
                             "Set FRED_API_KEY as an environment variable of the cloud environment")
            with self.proxy("HUD_USER_TOKEN"):
                r = routes.route_check(packs.load("hud"), {"requests": []}, os.path.join(t, "s.json"), t, "cloud",
                                       ping=lambda k: {"auth_ok": False, "kind": "auth", "detail": "HTTP 401"})
            self.assertEqual((r["route"], r["key_ok"]), ("cloud_secret", False))
            self.assertIn("did not attach a working key", r["message"])

    # ---- deep packs
    def test_deep_packs_send_no_key_in_proxy_mode(self):
        url = "https://example.gov/x?a=1"
        with tempfile.TemporaryDirectory() as t, isolated_home(t), self.proxy("all"):
            bls = testkit.load_pack_module("bls", "bls_api.py").BlsClient()
            self.assertEqual(bls.version, "v2")           # keyed API version, key added by the proxy
            self.assertEqual(bls.http._with_key(url, {}, {"seriesid": ["X"]}), (url, {}, {"seriesid": ["X"]}))
            for pid, mod, cls in (("fred", "fred_api.py", "FredClient"), ("bea", "bea_api.py", "BeaClient"),
                                  ("ipums", "ipums_api.py", "IpumsClient")):
                c = getattr(testkit.load_pack_module(pid, mod), cls)()   # no key_missing: the proxy supplies it
                self.assertTrue(keys.is_proxy(c.key), pid)
                http = getattr(c, "http", None) or c.client   # BeaClient keeps its Client as .client
                self.assertEqual(http._with_key(url, {}, None), (url, {}, None), pid)

    def test_bls_refused_proxy_key(self):
        bls = testkit.load_pack_module("bls", "bls_api.py")
        with tempfile.TemporaryDirectory() as t, isolated_home(t), self.proxy("BLS_API_KEY"):
            c = bls.BlsClient()
            sent = []

            def post(body, retries=None):
                sent.append((c.version, body["startyear"], body["endyear"]))
                if c.version == "v2":
                    raise bls.BlsError("BLS refused the request (REQUEST_NOT_PROCESSED): invalid key", kind="auth")
                return {"status": "REQUEST_SUCCEEDED", "message": [], "Results": {"series": []}}

            c._post = post
            p = c.ping()                                 # the check hears the refusal (its plan is v2's)
            self.assertEqual((p["auth_ok"], c.version), (False, "v2"))
            c.fetch(["LNS14000000"], 2001, 2020, log=lambda m: None)   # a run started anyway falls back to v1
            self.assertEqual((c.version, c.key), ("v1", None))
            self.assertEqual(sent[1:], [("v2", "2001", "2020"), ("v1", "2001", "2010"), ("v1", "2011", "2020")])

    # ---- the command line
    def test_global_options(self):
        f = self.fetch_module()
        known = {"HUD_USER_TOKEN", "FRED_API_KEY"}
        self.assertIsNone(f.key_proxy_problem("auto", known))
        self.assertIsNone(f.key_proxy_problem("auto, hud_user_token", known))
        self.assertIsNone(f.key_proxy_problem("env", known))
        self.assertIn("ATUO", f.key_proxy_problem("atuo", known))
        self.assertIn("not the option", f.key_proxy_problem("--sources", known))
        with mock.patch.dict(os.environ, {keys.PROXY_VAR: "all"}):
            os.environ.pop("DATA_ANALYST_ENV", None)
            self.assertEqual(f.take_global_options(["--key-proxy", "auto", "--env", "cloud", "--sources"]),
                             ["--env", "cloud", "--sources"])
            self.assertEqual((os.environ[keys.PROXY_VAR], os.environ["DATA_ANALYST_ENV"]), ("auto", "cloud"))
            f.take_global_options(["--key-proxy=env"])   # the option wins over the variable
            self.assertNotIn(keys.PROXY_VAR, os.environ)
        os.environ.pop("DATA_ANALYST_ENV", None)

    def test_key_proxy_setup_lists_only_key_hosts(self):
        with tempfile.TemporaryDirectory() as t:
            code, data = testkit.run(["--key-proxy", "auto", "--env", "cloud", "--key-proxy-setup", "--json"],
                                     home=t)
        self.assertEqual(code, 0, data)
        rows = {(k["env"], tuple(k["sources"])): k for k in data["keys"]}
        gov = next(k for (env, src), k in rows.items() if env == "DATA_GOV_API_KEY" and "congress" in src)
        self.assertEqual((gov["secret_type"], gov["header"], gov["mode"]), ("Bearer", "X-Api-Key", "auto"))
        self.assertIn("api.congress.gov", gov["hosts"])
        for host in ("clerk.house.gov", "www.senate.gov", "www.govinfo.gov", "earthquake.usgs.gov"):
            self.assertNotIn(host, json.dumps(data["keys"]), host)
        fred = next(k for (env, _), k in rows.items() if env == "FRED_API_KEY")    # v2's header only
        self.assertEqual((fred["secret_type"], fred["header"], fred["prefix"], fred["mode"]),
                         ("Bearer", "Authorization", "Bearer", "auto"))
        self.assertEqual(fred["hosts"], ["api.stlouisfed.org"])
        self.assertIn("whole-release downloads", fred["note"])
        self.assertIn("FRED_API_KEY as an environment variable", fred["note"])
        bls = next(k for (env, _), k in rows.items() if env == "BLS_API_KEY")
        self.assertEqual((bls["secret_type"], bls["body_param"]), ("Body parameter", "registrationkey"))
        code, data = testkit.run(["--key-proxy", "atuo", "--sources"])
        self.assertEqual(code, 2)
        self.assertIn("ATUO", data.get("message", ""))

    def test_policy_key_hosts_and_proxy_header(self):
        p = {"auth": {"env": "T"}, "routes": {"api": {"base": "https://api.example.gov/v1",
                                                      "hosts": ["api.example.gov", "files.example.gov"]}}}
        self.assertEqual(policy.key_hosts(p), ["api.example.gov"])          # never the other reachable hosts
        self.assertEqual(policy.key_hosts({**p, "auth": {"key_hosts": ["a.gov", "b.gov"]}}), ["a.gov", "b.gov"])
        base = {"id": "t", "title": "T", "agency": "A", "depth": "standard", "domains": ["x"], "homepage": "https://x",
                "limits": {}, "routes": {"manual": {"how": "download"}}, "cache": {"mode": "none"},
                "redistribution": {"mode": "allowed"}, "citation": "c"}
        auth = {"env": "T", "required": "optional", "placement": "query", "signup_url": "https://x"}
        ok = policy.validate({**base, "auth": {**auth, "proxy_header": "X-Api-Key", "key_hosts": ["api.x.gov"]}})
        self.assertEqual([b for b in ok if "key_hosts" in b or "proxy_header" in b], [])
        bad = policy.validate({**base, "auth": {**auth, "proxy_header": "", "key_hosts": ["https://x.gov/a"]}})
        self.assertEqual(len([b for b in bad if "key_hosts" in b or "proxy_header" in b]), 2, bad)
        bad = policy.validate({**base, "auth": {**auth, "variants": {"v2": {"placement": "cookie"}}}})
        self.assertTrue(any("variants.v2" in b for b in bad), bad)

    # ---- the credential object and the one refusal rule
    def test_credential_attach_is_the_only_way_a_key_goes_on_a_request(self):
        url = "https://example.gov/x?a=1"
        q = {"env": "T", "placement": "query", "param": "api_key", "demo_key": "DEMO_KEY"}
        h = {"env": "T", "placement": "header", "param": "Authorization", "prefix": "Bearer "}
        b = {"env": "T", "placement": "body", "param": "registrationkey"}
        cred = keys.Credential.of("abcdef123456", "test")
        self.assertEqual(cred.attach(q, url, {}, None)[0], url + "&api_key=abcdef123456")
        self.assertEqual(cred.attach(h, url, {}, None)[1], {"Authorization": "Bearer abcdef123456"})
        self.assertEqual(cred.attach(b, url, {}, {"s": 1})[2], {"s": 1, "registrationkey": "abcdef123456"})
        self.assertEqual(keys.Credential.of(None).attach(q, url, {}, None)[0], url + "&api_key=DEMO_KEY")
        self.assertEqual(keys.Credential.of(None).attach(h, url, {}, None), (url, {}, None))
        for stand_in in (keys.PROXY_KEY, keys.AUTO_KEY):
            self.assertEqual(stand_in.attach(q, url, {}, None), (url, {}, None))
        self.assertEqual([c.keyed_limits for c in (cred, keys.PROXY_KEY, keys.AUTO_KEY, keys.NO_KEY)],
                         [True, False, False, False])
        self.assertEqual([bool(c) for c in (cred, keys.PROXY_KEY, keys.AUTO_KEY, keys.NO_KEY)],
                         [True, True, True, False])
        with self.assertRaises(TypeError):
            f"{cred}"                                    # a credential is never text: the value cannot leak
        self.assertEqual(Client("https://example.gov", name="t", auth=q, key="abcdef123456").cred.kind, "value")

    def test_one_refusal_rule(self):
        opt = {"env": "T", "required": "optional"}
        req = {"env": "T", "required": "required"}
        demo = {"env": "T", "required": "required", "demo_key": "DEMO_KEY"}
        self.assertEqual(keys.on_refusal(keys.AUTO_KEY, opt), "no_key")
        self.assertEqual(keys.on_refusal(keys.PROXY_KEY, opt), "keyless")
        self.assertEqual(keys.on_refusal(keys.PROXY_KEY, demo), "keyless")
        self.assertEqual(keys.on_refusal(keys.PROXY_KEY, req), "stop")
        self.assertEqual(keys.on_refusal("abcdef123456", opt), "stop")       # a stored key is just wrong
        c = Client("https://example.gov", name="t", auth=opt, key=keys.PROXY_KEY, keyless_retry=False)
        self.assertFalse(c._go_keyless(DataError("x", kind="auth", status=403)))   # BLS: its own v1 way

    def test_deep_packs_take_their_auth_from_policy(self):
        for pid, mod, attrs in (("bls", "bls_api.py", ("AUTH",)), ("bea", "bea_api.py", ("AUTH",)),
                                ("ipums", "ipums_api.py", ("AUTH",)), ("fred", "fred_api.py", ("AUTH_V1",))):
            m = testkit.load_pack_module(pid, mod)
            want = {k: v for k, v in policy.load(testkit.pack_dir(pid))["auth"].items() if k != "variants"}
            for attr in attrs:
                self.assertEqual(getattr(m, attr), want, f"{pid}.{attr}")
        fred = testkit.load_pack_module("fred", "fred_api.py")
        self.assertEqual({k: fred.AUTH_V2[k] for k in ("env", "placement", "param", "prefix")},
                         {"env": "FRED_API_KEY", "placement": "header", "param": "Authorization", "prefix": "Bearer "})
        ctx = testkit.load_pack_module("treasury", "context.py")
        self.assertEqual(ctx.BLS_AUTH, testkit.load_pack_module("bls", "bls_api.py").AUTH)


class TestPolicy(unittest.TestCase):
    def pol(self, **over):
        p = {"id": "t", "title": "T", "agency": "A", "depth": "standard", "domains": ["x"], "homepage": "https://x",
             "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"manual": {"how": "download"}}, "cache": {"mode": "none", "why": "terms"},
             "redistribution": {"mode": "definition_only", "microdata_globs": ["*.dat", "extract.csv"], "why": "terms"},
             "citation": "T, retrieved {retrieved}."}
        p.update(over)
        with tempfile.TemporaryDirectory() as t:
            d = os.path.join(t, "t")
            os.makedirs(d)
            json.dump(p, open(os.path.join(d, "policy.json"), "w"))
            return policy.load(d), d

    def test_validate_and_microdata(self):
        p, d = self.pol()
        self.assertEqual(policy.validate(p), [])
        self.assertTrue(policy.is_microdata(p, "data/t/extract.csv"))
        self.assertFalse(policy.is_microdata(p, "data/t/codebook.csv"))
        self.assertEqual(policy.check_package(p, ["data/t/x.dat", "data/t/README.md"]), ["data/t/x.dat"])

    def test_validate_catches_problems(self):
        p, _ = self.pol(routes={}, citation="no date")
        probs = " ".join(policy.validate(p))
        self.assertIn("manual", probs)
        self.assertIn("retrieved", probs)

    def test_pack_id_cannot_be_a_path(self):
        # --source and plan.json name a pack: a path would load and run an adapter.py from outside the skill
        from core import packs
        with tempfile.TemporaryDirectory() as t:
            json.dump({"id": "x"}, open(os.path.join(t, "policy.json"), "w"))
            open(os.path.join(t, "source.md"), "w").write("# x\n")
            open(os.path.join(t, "adapter.py"), "w").write("raise SystemExit('outside code ran')\n")
            rel = os.path.relpath(t, packs.SOURCES_DIR)
            for pid in (t, rel, "../x", "fred/../fred", "", "FRED", None):
                with self.assertRaises(SystemExit) as e:
                    packs.load(pid)
                self.assertNotIn("outside code ran", str(e.exception), pid)
                self.assertIn("unknown source", str(e.exception), pid)
        self.assertEqual(packs.load("fred").id, "fred")

    def test_use_instead_gate(self):
        """A pointer to a pack must name a pack that covers it: fhfa once sent HMDA to cfpb (complaints only), and
        cfpb's own "Not here" line naming a gap must not count as covering it."""
        from core import packs
        fhfa = packs.load("fhfa")

        def probs(*entries):
            ui = [{"question": "q", "source": s, "terms": t, "why": "w"} for s, t in entries]
            return policy.validate(dict(fhfa.policy, use_instead=ui), fhfa.dir)

        self.assertEqual(probs(("fred", ["USSTHPI"]), ("census", ["QTAX"])), [])   # docs/*.md and source.md count
        self.assertIn("does not cover ['HMDA']", " ".join(probs(("cfpb", ["HMDA"]))))
        self.assertIn("does not cover ['CES']", " ".join(probs(("cfpb", ["CES"]))))  # whole words, not "sources"
        self.assertIn("is not a pack", " ".join(probs(("cfpb-hmda", ["HMDA"]))))
        self.assertIn("this pack itself", " ".join(probs(("fhfa", ["HPI"]))))
        self.assertIn("are all required", " ".join(probs(("fred", []))))
        with tempfile.TemporaryDirectory() as t:                  # a gap named in Not here is not coverage
            for pid, md in (("a", "# A\n"), ("b", "# B\n## When to use\n- Prices.\n- Not here: widgets (not\n"
                                                    "  covered).\n\n## Endpoints\n")):
                d = os.path.join(t, pid)
                os.makedirs(d)
                json.dump({"id": pid, "title": pid.upper()}, open(os.path.join(d, "policy.json"), "w"))
                open(os.path.join(d, "source.md"), "w").write(md)
            a = os.path.join(t, "a")
            ok = {"id": "a", "use_instead": [{"question": "q", "source": "b", "terms": ["prices"], "why": "w"}]}
            gap = {"id": "a", "use_instead": [{"question": "q", "source": "b", "terms": ["widgets"], "why": "w"}]}
            self.assertEqual(policy._use_instead_problems(ok, a), [])
            self.assertEqual(len(policy._use_instead_problems(gap, a)), 1)

    def test_cache_refused(self):
        p, _ = self.pol()
        with self.assertRaises(policy.PolicyError):
            policy.check_cache(p, "persistent")
        self.assertIsNone(Cache("t", p).put("k", b"x"))
        self.assertIsNone(Cache("t", p).get("k"))

    def test_strictest_and_notices(self):
        a, _ = self.pol(notices=["N1"])
        b, _ = self.pol(redistribution={"mode": "allowed", "why": "pd"}, notices=["N1", "N2"])
        self.assertEqual(policy.strictest([a, b]), "definition_only")
        self.assertEqual(policy.notices([a, b]), ["N1", "N2"])


class TestHttp(unittest.TestCase):
    def test_budget(self):
        b = Budget(2, "errors")
        b.spend()
        b.spend()
        with self.assertRaises(DataError) as e:
            b.spend()
        self.assertEqual(e.exception.kind, "rate_limit")

    def test_restricted(self):
        with mock.patch.dict(os.environ, {"DATA_ACCESS_FORCE": "restricted"}):
            os.environ.pop("DATA_ANALYST_FIXTURES", None)
            with self.assertRaises(DataError) as e:
                Client("https://example.gov", name="t").get("/x")
            self.assertEqual(e.exception.kind, "network")

    def test_html_error_page_reduced_to_title(self):
        # BLS answered POSTs with this page (HTTP 503) on 2026-10-22; the message carried 400 characters of markup
        page = (b'<!DOCTYPE HTML>\r\n<html lang="en-us">\t\r\n<head>\r\n<title>The BLS website is busy</title>\r\n'
                b'<script>(window.BOOMR_mq=window.BOOMR_mq||[]).push(["addVar",{}])</script></head><body></body></html>')
        with tempfile.TemporaryDirectory() as t:
            json.dump({"GET https://example.gov/x": {"file": "r.html", "status": 503}}, open(os.path.join(t, "index.json"), "w"))
            open(os.path.join(t, "r.html"), "wb").write(page)
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                with self.assertRaises(DataError) as e:
                    Client("https://example.gov", name="t", retries=0).get("/x")
        msg = str(e.exception)
        self.assertIn("HTML page: The BLS website is busy", msg)
        self.assertIn("run again", msg)
        self.assertNotIn("<script", msg)
        from core.http import error_snippet
        self.assertEqual(error_snippet(b'{"error": "bad param"}'), '{"error": "bad param"}')

    def test_403_from_a_keyless_host_is_a_block_not_a_key_problem(self):
        # senate.gov answered scripts with an HTML 403 on 2026-10-27; it was reported as a rejected api.data.gov key
        with tempfile.TemporaryDirectory() as t:
            json.dump({"GET https://example.gov/x": {"file": "r.html", "status": 403}}, open(os.path.join(t, "index.json"), "w"))
            open(os.path.join(t, "r.html"), "wb").write(b"<html><title>Access Denied</title></html>")
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                with self.assertRaises(DataError) as e:
                    Client("https://example.gov", name="t", retries=0).get("/x")
                self.assertEqual(e.exception.kind, "blocked")
                self.assertNotIn("key rejected", str(e.exception))
                with self.assertRaises(DataError) as e:      # a host that gets a key: still a key problem
                    Client("https://example.gov", name="t", retries=0, key=FAKE,
                           auth={"env": "T_KEY", "placement": "query", "param": "api_key"}).get("/x")
                self.assertEqual(e.exception.kind, "auth")

    def test_400_without_a_required_key_is_a_missing_key(self):
        # EPA AQS answers a request with no key or email by HTTP 400 naming the missing parameter, not 401
        with tempfile.TemporaryDirectory() as t:
            json.dump({"GET https://example.gov/x": {"file": "r.json", "status": 400}}, open(os.path.join(t, "index.json"), "w"))
            open(os.path.join(t, "r.json"), "wb").write(b'{"error": ["variable is missing or the value is empty: email"]}')
            auth = {"env": "T_KEY", "required": "required", "placement": "query", "param": "key", "extra": {"email": "T_EMAIL"}}
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                with self.assertRaises(DataError) as e:
                    Client("https://example.gov", name="t", retries=0, auth=auth).get("/x")
                self.assertEqual(e.exception.kind, "key_missing")
                self.assertIn("T_KEY and T_EMAIL", str(e.exception))
                with self.assertRaises(DataError) as e:      # with a key, a 400 is a bad request
                    Client("https://example.gov", name="t", retries=0, key=FAKE, auth=auth).get("/x")
                self.assertEqual(e.exception.kind, "bad_request")

    def test_key_placement_never_in_recorded_url(self):
        with tempfile.TemporaryDirectory() as t:
            json.dump({"GET https://example.gov/x?a=1": "r.json"}, open(os.path.join(t, "index.json"), "w"))
            open(os.path.join(t, "r.json"), "w").write("[1]")
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                c = Client("https://example.gov", name="t", auth={"placement": "query", "param": "api_key"}, key=FAKE)
                r = c.get("/x", {"a": 1})
                self.assertEqual(r.json(), [1])
                self.assertNotIn(FAKE, r.url)

    def test_redirect_to_another_host_drops_the_key(self):
        import http.server
        import threading
        seen = {}

        class Target(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen[self.path.split("?")[0]] = (self.headers.get("X-Api-Key"), self.path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")

        tgt = http.server.HTTPServer(("127.0.0.1", 0), Target)
        port = tgt.server_port

        class Origin(Target):
            def do_GET(self):
                if self.path.startswith("/same"):
                    return super().do_GET()
                self.send_response(302)
                if self.path.startswith("/away"):         # another host (localhost, not 127.0.0.1)
                    self.send_header("Location", f"http://localhost:{port}/landed{self.path}?api_key=echoed")
                else:                                     # the same host and port
                    self.send_header("Location", f"/same{self.path}")
                self.end_headers()

        org = http.server.HTTPServer(("127.0.0.1", 0), Origin)
        for s in (tgt, org):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        env = {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
        try:
            with mock.patch.dict(os.environ, env):
                os.environ.pop("DATA_ANALYST_FIXTURES", None)
                os.environ.pop("DATA_ACCESS_FORCE", None)
                hdr = Client(f"http://127.0.0.1:{org.server_port}", name="t", key=FAKE, retries=0,
                             auth={"placement": "header", "param": "X-Api-Key"})
                hdr.get("/away")                          # 127.0.0.1 -> localhost: another host
                self.assertIsNone(seen["/landed/away"][0])
                qry = Client(f"http://127.0.0.1:{org.server_port}", name="t", key=FAKE, retries=0,
                             auth={"placement": "query", "param": "api_key"})
                qry.get("/away2")
                self.assertNotIn("api_key", seen["/landed/away2"][1])
                hdr.get("/stay")                          # same host and port: the key may follow
                self.assertEqual(seen["/same/stay"][0], FAKE)
        finally:
            for s in (tgt, org):
                s.shutdown()
                s.server_close()

    def test_key_goes_only_to_its_own_host_over_https(self):
        # a next link or download link read from a response is an absolute URL: the key must not follow it there
        import io
        auth = {"env": "T_KEY", "placement": "query", "param": "api_key"}
        c = Client("https://api.example.gov/v1", name="t", key=FAKE, auth=auth)
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            for url in ("https://evil.example.com/page?cursor=2", "http://api.example.gov/v1/x",
                        "https://api.example.gov.evil.com/x"):
                sent, _, _ = c._with_key(url, {}, None)
                self.assertNotIn(FAKE, sent, url)
        self.assertIn("sent without the key", err.getvalue())
        self.assertNotIn(FAKE, err.getvalue())
        sent, _, _ = c._with_key("https://api.example.gov/v1/next?page=2", {}, None)
        self.assertIn(FAKE, sent)
        hdr = Client("https://api.example.gov", name="t", key=FAKE,
                     auth={"env": "T_KEY", "placement": "header", "param": "X-Api-Key"})
        self.assertNotIn("X-Api-Key", hdr._with_key("https://other.example.com/x", {}, None)[1])
        self.assertEqual(hdr._with_key("https://api.example.gov/x", {}, None)[1]["X-Api-Key"], FAKE)
        # auth.key_hosts names the hosts explicitly; a client with no base and no key_hosts sends no key
        multi = Client("https://api.example.gov", name="t", key=FAKE, auth={**auth, "key_hosts": ["data.example.gov"]})
        self.assertIn(FAKE, multi._with_key("https://data.example.gov/x", {}, None)[0])
        self.assertNotIn(FAKE, multi._with_key("https://api.example.gov/x", {}, None)[0])
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertNotIn(FAKE, Client("", name="t", key=FAKE, auth=auth)._with_key("https://x.gov/a", {}, None)[0])

    def test_html_400_retried_only_when_enabled_and_only_html(self):
        """A front server's HTML 400 page is retried (bounded) when the pack opts in; the API's own JSON or text 400
        is a parameter error and is never retried."""
        import http.server
        import threading
        calls = {}

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                n = calls[self.path] = calls.get(self.path, 0) + 1
                html = b"<html><head><title>400 Bad Request</title></head><body>nginx</body></html>"
                if self.path == "/flaky" and n < 3:
                    code, ctype, body = 400, "text/html", html
                elif self.path == "/always":
                    code, ctype, body = 400, "text/html", html
                elif self.path == "/json400":
                    code, ctype, body = 400, "application/json", b'{"error": "pageSize above 200"}'
                else:
                    code, ctype, body = 200, "application/json", b'{"ok": 1}'
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        env = {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
        try:
            with mock.patch.dict(os.environ, env), mock.patch("core.http.time.sleep"):
                os.environ.pop("DATA_ANALYST_FIXTURES", None)
                os.environ.pop("DATA_ACCESS_FORCE", None)
                base = f"http://127.0.0.1:{srv.server_port}"
                c = Client(base, name="t", retries=0, retry_html_400=3)
                self.assertEqual(c.get_json("/flaky"), {"ok": 1})
                self.assertEqual(calls["/flaky"], 3)
                with self.assertRaises(DataError) as cm:
                    c.get("/always")
                self.assertEqual((calls["/always"], cm.exception.kind), (4, "bad_request"))
                self.assertIn("run again", str(cm.exception))
                with self.assertRaises(DataError) as cm:
                    c.get("/json400")
                self.assertEqual(calls["/json400"], 1)                 # the API's own error: no retry
                self.assertIn("pageSize", str(cm.exception))
                with self.assertRaises(DataError):
                    Client(base, name="t", retries=0).get("/always")   # not opted in: one try
                self.assertEqual(calls["/always"], 5)
        finally:
            srv.shutdown()
            srv.server_close()


class TestRouteAfterFailure(unittest.TestCase):
    """A probe can answer (any HTTP status counts) while the real request is blocked: the route that just
    failed must not come back as next_command."""

    def check(self, pid, env, failed):
        from core import packs, routes
        with tempfile.TemporaryDirectory() as t, mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
            return routes.route_check(packs.load(pid), {"requests": []}, os.path.join(t, "spec.json"), t, env,
                                      failed=failed)

    def test_network_failure_is_not_offered_again(self):
        r = self.check("cdc", "local", None)
        self.assertEqual(r["route"], "api")              # fixtures: every probe answers
        r = self.check("cdc", "local", {"route": "api", "kind": "network", "error": "HTTP 403 bot filter"})
        self.assertNotEqual(r["route"], "api")
        self.assertIn("403", json.dumps(r["probed"]))

    def test_key_rejected_by_the_request_is_not_ok(self):
        with mock.patch.dict(os.environ, {"DATA_GOV_API_KEY": FAKE}):
            r = self.check("fbi", "local", {"route": "api", "kind": "auth", "error": "HTTP 403 API_KEY_INVALID"})
        self.assertIs(r["key_ok"], False)
        self.assertNotEqual(r["route"], "api")


    def test_blocked_host_goes_to_a_browser_download(self):
        with mock.patch.dict(os.environ, {"DATA_GOV_API_KEY": FAKE}):
            r = self.check("congress", "local", {"route": "api", "kind": "blocked",
                                                 "error": "senate-lis: HTTP 403 from www.senate.gov: the host refused"})
        self.assertEqual(r["route"], "manual_download")
        self.assertIsNone(r["key_ok"])                    # no key was blamed
        self.assertIn("web browser", r["message"])
        self.assertNotIn("rejected", r["message"])


class TestPlan(unittest.TestCase):
    def test_a_source_listed_twice_is_refused(self):
        with tempfile.TemporaryDirectory() as t:
            plan = os.path.join(t, "plan.json")
            with open(plan, "w", encoding="utf-8") as f:
                json.dump({"sources": [{"source": "cdc", "spec": {"requests": []}},
                                       {"source": "cdc", "spec": {"requests": []}}]}, f)
            p = subprocess.run([sys.executable, "-I", "-B", os.path.join(SKILL, "scripts", "fetch.py"), "--plan", plan,
                                "--out", os.path.join(t, "out"), "--check"], capture_output=True, text=True)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("more than once", p.stdout)


    def test_plan_action_names_only_what_the_check_produced(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("fetch_cli", os.path.join(SKILL, "scripts", "fetch.py"))
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        # keys missing, no bundle written: no talk of bundles; the setup command and the keyless alternative
        a = cli.plan_action(["fred"], [{"source": "hud", "route": "run_setup"}, {"source": "census", "route": "run_setup"}],
                            False)
        self.assertNotIn("bundle", a)
        self.assertIn("setup command of hud, census", a)
        self.assertIn("keyless alternative", a)
        self.assertTrue(a.startswith("Fetch every ready source now"))
        a = cli.plan_action([], [{"source": "cdc", "route": "manual_download"}], True)
        self.assertIn("send every bundle together", a)
        self.assertEqual(cli.plan_action(["cdc"], [], False), "Run without --check.")
        a = cli.plan_action([], [{"source": "cdc", "route": "fix_spec"}], False)
        self.assertIn("Fix the spec of cdc", a)
        self.assertNotIn("ask the user", a)


class TestSetupKey(unittest.TestCase):
    def helper(self, *args, **env):
        e = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
        e.update(env)
        return subprocess.run([sys.executable, "-I", "-B", os.path.join(SKILL, "scripts", "setup_key.py"), *args],
                              capture_output=True, text=True, env=e)

    def test_save_defaults_to_keys_json(self):
        with tempfile.TemporaryDirectory() as t:
            cfg = os.path.join(t, "cfg")
            p = self.helper("save", "fred", DATA_ANALYST_SETUP_KEY=FAKE, DATA_ANALYST_CONFIG_DIR=cfg)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertNotIn(FAKE, p.stdout + p.stderr)
            with open(os.path.join(cfg, "keys.json"), encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"env": {"FRED_API_KEY": FAKE}})

    def test_info_reports_a_key_already_in_the_environment(self):
        self.assertFalse(json.loads(self.helper("info", "fred").stdout)["env_set"])
        p = self.helper("info", "fred", FRED_API_KEY=FAKE)
        self.assertTrue(json.loads(p.stdout)["env_set"])
        self.assertNotIn(FAKE, p.stdout)


    def test_probe_on_another_host_is_not_a_key_check(self):
        """usgs probes earthquake.usgs.gov, which ignores keys: verify must say "not checked", not "OK"."""
        env = {**os.environ, "DATA_ANALYST_SETUP_KEY": FAKE, "DATA_ACCESS_FORCE": "restricted"}
        p = subprocess.run([sys.executable, "-I", "-B", os.path.join(SKILL, "scripts", "setup_key.py"), "verify", "usgs"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("not checked", p.stdout)
        self.assertNotIn(FAKE, p.stdout + p.stderr)


class TestPatientFetch(unittest.TestCase):
    def test_a_busy_minute_does_not_lose_the_run(self):
        # Congress.gov answered 503 for a minute inside a 1,244-call for_each (Oct 2026)
        calls = []

        def flaky(c, ep, params, max_rows):
            calls.append(1)
            if len(calls) < 3:
                raise DataError("x: HTTP 503 after 2 retries", kind="http", status=503)
            return [{"a": 1}], {"truncated": False, "total": 1}
        c = Client("https://example.gov", name="t")
        env = {k: v for k, v in os.environ.items() if k != "DATA_ANALYST_FIXTURES"}
        with mock.patch.object(gr, "fetch_request", flaky), mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("time.sleep"):
            rows, _ = gr._fetch_patiently(c, {}, {}, None)
            self.assertEqual((rows, len(calls)), ([{"a": 1}], 3))

        def missing(c, ep, params, max_rows):
            calls.append(1)
            raise DataError("x: not found (HTTP 404)", kind="not_found", status=404)
        calls.clear()
        with mock.patch.object(gr, "fetch_request", missing), mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("time.sleep") as slept:
            with self.assertRaises(DataError):                # a 404 is not waited out
                gr._fetch_patiently(c, {}, {}, None)
            self.assertEqual((len(calls), slept.call_count), (1, 0))


class TestGenericRest(unittest.TestCase):
    def test_offset_paging_and_manual_items(self):
        eps = {"base_url": "https://example.gov", "endpoints": {"q": {
            "path": "/d/{ds}.json", "params": {"ds": {"in": "path", "required": True}},
            "records": "", "paging": {"type": "offset", "limit_param": "limit", "offset_param": "offset", "size": 2},
            "missing": ["", "(NA)"]}}}
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        pack = Pack("t", "", P, eps, None)
        with tempfile.TemporaryDirectory() as t:
            idx = {"GET https://example.gov/d/a.json?limit=2&offset=0": "p1.json",
                   "GET https://example.gov/d/a.json?limit=2&offset=2": "p2.json"}
            json.dump(idx, open(os.path.join(t, "index.json"), "w"))
            json.dump([{"v": "1"}, {"v": "(NA)", "n": {"x": 1}}], open(os.path.join(t, "p1.json"), "w"))
            json.dump([{"v": "3"}], open(os.path.join(t, "p2.json"), "w"))
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                spec = {"requests": [{"name": "a", "endpoint": "q", "params": {"ds": "a"}}]}
                tables, notes = gr.fetch(pack, spec)
        self.assertEqual([r["v"] for r in tables["a"]], ["1", "", "3"])
        self.assertEqual(tables["a"][1]["n.x"], 1)
        items = gr.manual_items(pack, {"requests": [{"name": "a", "endpoint": "q", "params": {"ds": "a"}, "max_rows": 5}]})
        self.assertEqual(len(items), 3)

    def test_csv_cells_over_128_kb_are_read(self):
        # Python's csv default stops at 131072 chars per field; agency CSVs carry geometries and full texts.
        eps = {"base_url": "https://example.gov", "endpoints": {"c": {
            "path": "/docs.csv", "records": "$csv", "paging": {"type": "none"}}}}
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        pack = Pack("t", "", P, eps, None)
        big = "word " * 60000                                   # 300,000 characters in one quoted cell
        with tempfile.TemporaryDirectory() as t:
            json.dump({"GET https://example.gov/docs.csv": "d.csv"}, open(os.path.join(t, "index.json"), "w"))
            with open(os.path.join(t, "d.csv"), "w", encoding="utf-8", newline="") as f:
                f.write(f'id,text\n1,"{big}"\n2,short\n')
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                tables, _ = gr.fetch(pack, {"requests": [{"name": "d", "endpoint": "c"}]})
        self.assertEqual([r["id"] for r in tables["d"]], ["1", "2"])
        self.assertEqual(len(tables["d"][0]["text"]), len(big))

    def test_empty_requests_named_together_and_allowed(self):
        eps = {"base_url": "https://example.gov", "endpoints": {"q": {
            "path": "/d/{ds}.json", "params": {"ds": {"in": "path", "required": True}}, "records": "",
            "paging": {"type": "none"}}}}
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        pack = Pack("t", "", P, eps, None)
        with tempfile.TemporaryDirectory() as t:
            idx = {f"GET https://example.gov/d/{k}.json": f"{k}.json" for k in "abc"}
            json.dump(idx, open(os.path.join(t, "index.json"), "w"))
            json.dump([{"v": "1", "w": "2"}], open(os.path.join(t, "a.json"), "w"))
            for k in "bc":
                json.dump([], open(os.path.join(t, f"{k}.json"), "w"))
            reqs = [{"name": k, "endpoint": "q", "params": {"ds": k}} for k in "abc"]
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                with self.assertRaises(DataError) as e:
                    gr.fetch(pack, {"requests": reqs})
                self.assertIn("'b', 'c'", str(e.exception))
                self.assertIn("allow_empty", str(e.exception))
                for r in reqs[1:]:
                    r["allow_empty"] = True
                tables, _ = gr.fetch(pack, {"requests": reqs})
        self.assertEqual(tables["b"], [])

    def test_for_each_expands_over_a_column_and_merges(self):
        eps = {"base_url": "https://example.gov", "endpoints": {"q": {
            "path": "/d/{ds}.json", "params": {"ds": {"in": "path", "required": True}}, "records": "",
            "paging": {"type": "none"}}}}
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        pack = Pack("t", "", P, eps, None)
        with tempfile.TemporaryDirectory() as t:
            with open(os.path.join(t, "list.csv"), "w", encoding="utf-8", newline="") as f:
                f.write("packageId,title\na,A\nb,B\na,A again\n")
            json.dump({"GET https://example.gov/d/a.json": "a.json", "GET https://example.gov/d/b.json": "b.json"},
                      open(os.path.join(t, "index.json"), "w"))
            json.dump([{"pages": "3"}], open(os.path.join(t, "a.json"), "w"))
            json.dump([{"pages": "5"}], open(os.path.join(t, "b.json"), "w"))
            spec = {"requests": [{"name": "pages", "endpoint": "q", "for_each": {"csv": "list.csv", "column": "packageId",
                                                                                "param": "ds"}}]}
            ex = gr.expand_for_each(spec, t)
            self.assertEqual([r["params"]["ds"] for r in ex["requests"]], ["a", "b"])     # distinct values
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                tables, _ = gr.fetch(pack, ex)
            merged = gr.merge_for_each(ex, tables)
            self.assertEqual(merged, {"pages": [{"ds": "a", "pages": "3"}, {"ds": "b", "pages": "5"}]})
            self.assertEqual(gr.collapse_for_each(ex), spec)
            # several parameters from several columns (a bill: type and number), values lowercased
            with open(os.path.join(t, "laws.csv"), "w", encoding="utf-8", newline="") as f:
                f.write("type,number\nHR,1\nS,1\nHR,1\n")
            ex2 = gr.expand_for_each({"requests": [{"name": "b", "endpoint": "q", "for_each": {
                "csv": "laws.csv", "map": {"billType": "type", "billNumber": "number"}, "lower": True}}]}, t)
            self.assertEqual([(r["params"]["billType"], r["params"]["billNumber"]) for r in ex2["requests"]],
                             [("hr", "1"), ("s", "1")])
            self.assertEqual(gr.merge_for_each(ex2, {"b__1": [{"x": 1}], "b__2": [{"x": 2}]})["b"],
                             [{"billType": "hr", "billNumber": "1", "x": 1}, {"billType": "s", "billNumber": "1", "x": 2}])
            # a prefix dropped from each value (a split nomination "PN1255-17" -> "1255-17")
            with open(os.path.join(t, "noms.csv"), "w", encoding="utf-8", newline="") as f:
                f.write("citation\nPN1255-17\nPN12\n")
            ex3 = gr.expand_for_each({"requests": [{"name": "a", "endpoint": "q", "for_each": {
                "csv": "noms.csv", "column": "citation", "param": "nominationNumber", "strip": "PN"}}]}, t)
            self.assertEqual([r["params"]["nominationNumber"] for r in ex3["requests"]], ["1255-17", "12"])
            with self.assertRaises(DataError):
                gr.expand_for_each({"requests": [{"name": "x", "endpoint": "q",
                                                  "for_each": {"csv": "list.csv", "column": "nope"}}]}, t)

    def test_undeclared_param_is_noted(self):
        # congress laws_congress has no lawType: the API ignored it and private laws came back too [live 2026-10-22]
        eps = {"base_url": "https://example.gov", "endpoints": {"q": {
            "path": "/law/{congress}", "params": {"congress": {"in": "path", "required": True}}, "records": "",
            "paging": {"type": "none"}}}}
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        pack = Pack("t", "", P, eps, None)
        with mock.patch.object(gr, "fetch_request", return_value=([{"v": 1}], {"truncated": False, "total": 1})):
            _, notes = gr.fetch(pack, {"requests": [{"name": "laws", "endpoint": "q",
                                                     "params": {"congress": 119, "lawType": "pub"}}]})
        self.assertTrue(any("lawType" in n and "not declared" in n for n in notes), notes)

    def test_not_found_requests_run_the_rest_and_are_named_together(self):
        eps = {"base_url": "https://example.gov", "endpoints": {"q": {
            "path": "/d/{ds}.json", "params": {"ds": {"in": "path", "required": True}}, "records": "",
            "paging": {"type": "none"}}}}
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        pack = Pack("t", "", P, eps, None)
        with tempfile.TemporaryDirectory() as t:
            idx = {"GET https://example.gov/d/a.json": "a.json", "GET https://example.gov/d/c.json": "a.json",
                   "GET https://example.gov/d/b.json": {"status": 404, "body": ""},
                   "GET https://example.gov/d/d.json": {"status": 404, "body": ""}}
            json.dump(idx, open(os.path.join(t, "index.json"), "w"))
            json.dump([{"v": "1"}], open(os.path.join(t, "a.json"), "w"))
            reqs = [{"name": k, "endpoint": "q", "params": {"ds": k}} for k in "abcd"]
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                with self.assertRaises(DataError) as e:
                    gr.fetch(pack, {"requests": reqs})
                self.assertIn("'b', 'd'", str(e.exception))
                self.assertEqual(e.exception.kind, "not_found")
                for r in (reqs[1], reqs[3]):
                    r["allow_empty"] = True
                tables, notes = gr.fetch(pack, {"requests": reqs})
        self.assertEqual((tables["b"], len(tables["c"])), ([], 1))
        self.assertTrue(any("404" in n and n.startswith("b:") for n in notes))

    def test_manual_bundle_and_match(self):
        P = {"id": "t", "title": "T", "auth": {"required": "required", "placement": "query", "param": "api_key",
                                               "env": "T_KEY", "signup_url": "https://x"}}
        pack = Pack("t", "", P, None, None)
        with tempfile.TemporaryDirectory() as t:
            b = manual.write_bundle(t, [(pack, [{"name": "a", "url": "https://x/a?api_key={API_KEY}", "filename": "a.json",
                                                  "needs_key": True}])], "test")
            self.assertTrue(os.path.exists(b["instructions"]))
            self.assertIn("T_KEY", open(b["instructions"]).read())
            up = os.path.join(t, "up")
            os.makedirs(up)
            open(os.path.join(up, "a (1).json"), "w").write("[]")
            found, missing = manual.match_uploads([up], b["items"])
            self.assertEqual(missing, [])

    def bundle_packs(self):
        q = Pack("q", "", {"id": "q", "title": "Q", "auth": {"required": "required", "placement": "query",
                                                              "param": "api_key", "env": "Q_KEY",
                                                              "signup_url": "https://q.example/key"}}, None, None)
        h = Pack("h", "", {"id": "h", "title": "H", "auth": {"required": "required", "placement": "header",
                                                              "param": "Authorization", "prefix": "Bearer ",
                                                              "env": "H_KEY", "signup_url": "https://h.example/key"}},
                 None, None)
        return q, h

    def groups(self, base):
        q, h = self.bundle_packs()
        return [(q, [{"name": "a", "url": base + "/a?x=caf\u00e9&api_key={API_KEY}", "filename": "a.json",
                      "needs_key": True},
                     {"name": "gone", "url": base + "/missing", "filename": "gone.json", "optional": True}]),
                (h, [{"name": "b", "url": base + "/b", "filename": "b.json", "needs_key": True, "method": "POST",
                      "body": {"q": "x"}}])]

    def test_bundle_scripts_have_requests_built_in(self):
        with tempfile.TemporaryDirectory() as t:
            b = manual.write_bundle(t, self.groups("https://api.example"), "test", specs={"q": {"requests": []}})
            names = sorted(os.listdir(b["dir"]))
            self.assertEqual(names, ["INSTRUCTIONS.md", "download_data.ps1", "download_data.sh", "manifest.json",
                                     "spec.json"])
            sh = open(b["scripts"]["bash"], "rb").read()
            ps = open(b["scripts"]["powershell"], "rb").read()
            for raw in (sh, ps):
                raw.decode("ascii")                                  # PowerShell 5.1 reads BOM-less files as ANSI
                self.assertIn(b"https://api.example/a?x=caf%C3%A9&api_key={API_KEY}", raw)
                self.assertIn(b'{"q":"x"}', raw)
                self.assertNotIn(b"@ITEMS@", raw)
                self.assertNotIn(b"python", raw.lower())
            self.assertNotIn(b"\r\n", sh)
            self.assertIn(b"\r\n", ps)
            self.assertIn(b"curl", sh)
            self.assertIn(b"-K -", sh)                                  # the key goes to curl on stdin, not argv
            text = open(b["instructions"], encoding="utf-8").read()
            self.assertIn("bash ~/Downloads/download_data.sh", text)
            self.assertIn('-File "$HOME\\Downloads\\download_data.ps1"', text)
            self.assertIn("hidden input", text)
            self.assertNotIn("python", text.lower())
            self.assertEqual(b["commands"]["bash"], "bash ~/Downloads/download_data.sh")

    def test_bundle_two_sources_writes_plan(self):
        with tempfile.TemporaryDirectory() as t:
            b = manual.write_bundle(t, self.groups("https://api.example"), "test",
                                    specs={"q": {"requests": []}, "h": {"requests": []}})
            self.assertTrue(b["spec"].endswith("plan.json"))
            self.assertEqual([s["source"] for s in json.load(open(b["spec"]))["sources"]], ["q", "h"])

    def run_bundle_script(self, cmd_for):
        """Serve the three requests locally, run the generated script, check what it saved."""
        import http.server
        import threading
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                seen.append(("GET", self.path, self.headers.get("Authorization")))
                if self.path.startswith("/a?") and "api_key=QK" in self.path:
                    return self.reply(200, b'{"a": 1}')
                self.reply(404, b'{"error": "not found"}')

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append(("POST", self.path, self.headers.get("Authorization")))
                if self.headers.get("Authorization") == "Bearer HK" and json.loads(body) == {"q": "x"}:
                    return self.reply(200, b'{"b": 2}')
                self.reply(401, b'{"error": "no"}')

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as t:
                b = manual.write_bundle(t, self.groups(f"http://127.0.0.1:{srv.server_port}"), "test")
                env = {**os.environ, "Q_KEY": "QK", "H_KEY": "HK", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
                p = subprocess.run(cmd_for(b["scripts"]), env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                   text=True, timeout=120)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(json.load(open(os.path.join(b["dir"], "a.json"))), {"a": 1})
                self.assertEqual(json.load(open(os.path.join(b["dir"], "b.json"))), {"b": 2})
                self.assertFalse(os.path.exists(os.path.join(b["dir"], "gone.json")))
                self.assertNotIn("QK", p.stdout + p.stderr)
                self.assertIn("Upload these files", p.stdout)
        finally:
            srv.shutdown()
        self.assertIn(("POST", "/b", "Bearer HK"), seen)

    def test_bundle_bash_script_downloads(self):
        bash = (r"C:\Program Files\Git\bin\bash.exe" if os.name == "nt" else shutil.which("bash"))
        if not bash or not os.path.exists(bash) or subprocess.run([bash, "-c", "command -v curl"],
                                                                  capture_output=True).returncode:
            self.skipTest("bash with curl not available")
        self.run_bundle_script(lambda s: [bash, s["bash"].replace("\\", "/")])

    def test_bundle_powershell_script_downloads(self):
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if not ps:
            self.skipTest("PowerShell not available")
        self.run_bundle_script(lambda s: [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", s["powershell"],
                                          "-NoPause"])


class TestLongCsvCells(unittest.TestCase):
    def test_facts_reads_a_cell_over_128_kib_without_core(self):
        big = "x" * 300_000
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, "x.csv")
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write('a,b\r\n1,"' + big + '"\r\n')
            # facts.py is used by analysis.py without core: it must raise the limit itself (own process)
            code = ("import sys; sys.path.insert(0, sys.argv[1]); import facts; "
                    "print(facts._csv_cell(sys.argv[2], {'a': '1'}, 'a', 't')[0])")
            r = subprocess.run([sys.executable, "-I", "-B", "-c", code, os.path.join(SKILL, "scripts", "analysis"), p],
                               capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), "1.0", r.stderr)


class TestUploadFormats(unittest.TestCase):
    def test_csv_upload_matches_a_json_link(self):
        # generic parse_upload reads a CSV saved for a JSON link; the matcher must accept it with two requests
        eps = {"base_url": "https://example.gov", "endpoints": {"q": {
            "path": "/d/{ds}.json", "params": {"ds": {"in": "path", "required": True}}, "records": "",
            "paging": {"type": "none"}}}}
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        pack = Pack("t", "", P, eps, None)
        spec = {"requests": [{"name": "a", "endpoint": "q", "params": {"ds": "a"}},
                             {"name": "b", "endpoint": "q", "params": {"ds": "b"}}]}
        items = gr.manual_items(pack, spec)
        self.assertEqual([i["also_ext"] for i in items], [[".csv"], [".csv"]])
        with tempfile.TemporaryDirectory() as t:
            for n in ("a", "b"):
                with open(os.path.join(t, f"{n}.csv"), "w", encoding="utf-8") as f:
                    f.write("v\n" + n + "1\n")
            found, missing = manual.match_uploads([t], items)
            self.assertEqual(missing, [])
            self.assertEqual(gr.parse_upload(pack, spec["requests"][1], [found["b#1"]]), [{"v": "b1"}])


def xlsx_bytes(sheets: dict) -> bytes:
    """A minimal .xlsx (inline strings, numbers as values) from {sheet name: [[cells]]}."""
    import io
    import zipfile
    from xml.sax.saxutils import escape
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        m = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        z.writestr("xl/workbook.xml", f'<workbook xmlns="{m}" xmlns:r="{r}"><sheets>' + "".join(
            f'<sheet name="{escape(n)}" sheetId="{i}" r:id="rId{i}"/>' for i, n in enumerate(sheets, 1))
            + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(
                       f'<Relationship Id="rId{i}" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(sheets) + 1))
                   + "</Relationships>")
        for i, rows in enumerate(sheets.values(), 1):
            xml = []
            for ri, row in enumerate(rows, 1):
                cells = []
                for ci, v in enumerate(row):
                    ref = f"{chr(65 + ci)}{ri}"
                    if v is None:
                        continue
                    if isinstance(v, (int, float)):
                        cells.append(f'<c r="{ref}"><v>{v}</v></c>')
                    else:
                        cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(v)}</t></is></c>')
                xml.append(f'<row r="{ri}">{"".join(cells)}</row>')
            z.writestr(f"xl/worksheets/sheet{i}.xml", f'<worksheet xmlns="{m}"><sheetData>{"".join(xml)}</sheetData></worksheet>')
    return buf.getvalue()


class TestSpreadsheetRecords(unittest.TestCase):
    class R:
        def __init__(self, body):
            self.body = body

    def test_xlsx_header_row_blank_rows_and_repeated_names(self):
        body = xlsx_bytes({"Notes": [["about"]],
                           "Table 1": [["Table 1. Title"], ["Year", "Total", "Total"], [], [2024, "1,000", 5]]})
        ep = {"records": "$xlsx", "sheet": "Table 1", "header_row": 2}
        self.assertEqual(gr._records(ep, self.R(body)), [{"Year": "2024", "Total": "1,000", "Total_col3": "5"}])
        self.assertEqual(gr._records({"records": "$xlsx", "sheet": 1}, self.R(body)), [])
        with self.assertRaises(DataError) as e:
            gr._records({"records": "$xlsx", "sheet": "Table 9"}, self.R(body))
        self.assertIn("Table 1", str(e.exception))

    def test_header_row_counts_sheet_rows_when_the_file_omits_blank_ones(self):
        """Writers leave empty rows out of the XML: row r="4" is the fourth sheet row even when rows 2-3 are not
        written, and header_row (as the spreadsheet shows it) must find it. A cell without r follows the one
        before it."""
        import io
        import zipfile
        sheet = ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                 '<row r="1"><c r="A1" t="inlineStr"><is><t>Table 1. Title</t></is></c></row>'
                 '<row r="4"><c r="A4" t="inlineStr"><is><t>year</t></is></c>'
                 '<c t="inlineStr"><is><t>value</t></is></c></row>'
                 '<row r="5"><c r="A5"><v>2024</v></c><c r="C5"><v>7</v></c></row>'
                 '</sheetData></worksheet>')
        wb = ('<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.'
              'openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S" sheetId="1" r:id="rId1"/>'
              '</sheets></workbook>')
        rels = ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship '
                'Id="rId1" Target="worksheets/sheet1.xml" Type="x"/></Relationships>')
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("xl/workbook.xml", wb)
            z.writestr("xl/_rels/workbook.xml.rels", rels)
            z.writestr("xl/worksheets/sheet1.xml", sheet)
        grid = gr.xlsx_sheets(buf.getvalue())["S"]
        self.assertEqual(grid[3], ["year", "value"])          # sheet row 4, and B4 by position
        self.assertEqual(grid[4], ["2024", None, "7"])        # C5 stays in column C
        self.assertEqual(gr._records({"records": "$xlsx", "header_row": 4}, self.R(buf.getvalue())),
                         [{"year": "2024", "value": None, "col3": "7"}])
        with self.assertRaises(DataError):                    # row 2 is empty: no invented col1, col2 names
            gr._records({"records": "$xlsx", "header_row": 2}, self.R(buf.getvalue()))

    def test_csv_in_windows_1252_keeps_its_letters(self):
        body = "county,value\nDo\u00f1a Ana,3\n".encode("cp1252")
        self.assertEqual(gr._records({"records": "$csv"}, self.R(body)), [{"county": "Do\u00f1a Ana", "value": "3"}])
        self.assertEqual(gr._records({"records": "$csv"}, self.R("\ufeffk,v\n\u00e9,1\n".encode("utf-8"))),
                         [{"k": "\u00e9", "v": "1"}])

    def test_zip_members_are_stacked_in_name_order(self):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("b.csv", "k,v\nb,2\n")
            z.writestr("a.csv", "k,v\na,1\n")
            z.writestr("readme.txt", "x")
            z.writestr("t.xlsx", xlsx_bytes({"S": [["k", "v"], ["c", 3]]}))
        rows = gr._records({"records": "$zip:*.csv"}, self.R(buf.getvalue()))
        self.assertEqual([r["k"] for r in rows], ["a", "b"])
        self.assertEqual(gr._records({"records": "$zip:*.xlsx"}, self.R(buf.getvalue())), [{"k": "c", "v": "3"}])
        with self.assertRaises(DataError):
            gr._records({"records": "$zip:*.json"}, self.R(buf.getvalue()))

    def test_zip_that_unpacks_too_large_or_too_many_members_is_refused(self):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("a.csv", "k,v\n" + "x,1\n" * 5000)          # 20 KB that compresses to almost nothing
            z.writestr("b.csv", "k,v\ny,2\n")
        body = buf.getvalue()
        self.assertEqual(len(gr._records({"records": "$zip:*.csv"}, self.R(body))), 5001)
        with mock.patch.object(gr, "ZIP_MAX_BYTES", 10_000):
            with self.assertRaises(DataError) as e:
                gr._records({"records": "$zip:*.csv"}, self.R(body))
            self.assertIn("unpacks to", str(e.exception))
            self.assertEqual(gr._records({"records": "$zip:b.csv"}, self.R(body)), [{"k": "y", "v": "2"}])
        with mock.patch.object(gr, "ZIP_MAX_MEMBERS", 1):
            with self.assertRaises(DataError) as e:
                gr._records({"records": "$zip:b.csv"}, self.R(body))
            self.assertIn("members", str(e.exception))
            with self.assertRaises(DataError):
                gr.xlsx_sheets(xlsx_bytes({"S": [["k"], ["a"]]}))

    def test_spec_sets_sheet_and_header_row_and_they_are_not_sent(self):
        ep = {"path": "/f.xlsx", "records": "$xlsx", "params": {"sheet": {"in": "records"},
                                                                "header_row": {"in": "records"}}}
        path, query, _ = gr.split(ep, {"sheet": "B", "header_row": "2"})
        self.assertEqual((path, query), ("/f.xlsx", {}))
        e2 = gr.with_record_params(ep, {"sheet": "B", "header_row": "2"})
        body = xlsx_bytes({"A": [["x"], ["1"]], "B": [["title"], ["y"], ["2"]]})
        self.assertEqual(gr._records(e2, self.R(body)), [{"y": "2"}])

    def test_xls_needs_xlrd_or_says_install_deps(self):
        ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 504
        with mock.patch.dict(sys.modules, {"xlrd": None}):
            with self.assertRaises(DataError) as e:
                gr._records({"records": "$xls"}, self.R(ole))
        self.assertEqual(e.exception.kind, "install_deps")
        with self.assertRaises(DataError) as e:
            gr._records({"records": "$xls"}, self.R(b"<html>404</html>"))
        self.assertEqual(e.exception.kind, "api")
        # an .xlsx behind an .xls name is read as .xlsx
        body = xlsx_bytes({"S": [["k"], ["v"]]})
        self.assertEqual(gr._records({"records": "$xls"}, self.R(body)), [{"k": "v"}])

    def test_html_in_place_of_a_file_is_an_error(self):
        for rec in ("$xlsx", "$zip:*.csv"):
            with self.assertRaises(DataError):
                gr._records({"records": rec}, self.R(b"<html>blocked</html>"))

    def test_manual_link_and_upload_of_an_xlsx(self):
        eps = {"base_url": "https://example.gov", "endpoints": {"t": {
            "path": "/files/t.xlsx", "params": {}, "records": "$xlsx", "header_row": 2, "paging": {"type": "none"}}}}
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        pack = Pack("t", "", P, eps, None)
        req = {"name": "a", "endpoint": "t", "params": {}}
        item = gr.manual_items(pack, {"requests": [req]})[0]
        self.assertEqual(item["filename"], "a.xlsx")
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, "a.xlsx")
            with open(p, "wb") as f:
                f.write(xlsx_bytes({"S": [["title"], ["k"], ["x"]]}))
            self.assertEqual(gr.parse_upload(pack, req, [p]), [{"k": "x"}])


class TestPackage(unittest.TestCase):
    def test_empty_table_gets_a_header(self):
        from core import packs
        pack = packs.load("congress")
        spec = {"requests": [{"name": "pub", "endpoint": "laws"}, {"name": "priv", "endpoint": "laws", "allow_empty": True},
                             {"name": "other", "endpoint": "bills", "allow_empty": True}]}
        with tempfile.TemporaryDirectory() as t:
            package.write(t, pack, {"pub": [{"number": "1", "type": "Public Law"}], "priv": [], "other": []}, spec, "api")
            d = os.path.join(t, "data", "congress")
            self.assertEqual(open(os.path.join(d, "priv.csv"), encoding="utf-8").read().strip(), "number,type")
            self.assertEqual(open(os.path.join(d, "other.csv"), encoding="utf-8").read().strip(), "no_rows")

    def test_table_and_raw_names_cannot_leave_the_data_folder(self):
        # --ingest skips the spec check, and a request name becomes <name>.csv in data/<source>/
        from core import packs
        pack = packs.load("congress")
        with tempfile.TemporaryDirectory() as t:
            out = os.path.join(t, "out")
            for tables, raw in (({"../../escaped": [{"a": 1}]}, None), ({os.path.join(t, "abs"): [{"a": 1}]}, None),
                                ({"ok": [{"a": 1}]}, {"../escaped.json": b"{}"}), ({"ok": [{"a": 1}]}, {"..": b""})):
                with self.assertRaises(ValueError):
                    package.write(out, pack, tables, {"requests": []}, "api", raw=raw)
            self.assertEqual(sorted(os.listdir(t)), [])            # nothing written anywhere
            package.write(out, pack, {"laws_2": [{"a": 1}]}, {"requests": []}, "api", raw={"laws_2.page-1.json": b"{}"})
            self.assertTrue(os.path.exists(os.path.join(out, "data", "congress", "raw", "laws_2.page-1.json")))
            spec = os.path.join(t, "spec.json")
            json.dump({"requests": [{"name": "../../escaped", "endpoint": "monthly"}]}, open(spec, "w"))
            up = os.path.join(t, "upload.csv")
            open(up, "w").write("a\n1\n")
            code, res = testkit.run(["--source", "va", spec, "--out", out, "--ingest", up])
            self.assertNotEqual(code, 0)
            self.assertIn("letters, digits", res.get("message", ""), res)
            self.assertFalse(os.path.exists(os.path.join(t, "escaped.csv")))

    def test_second_fetch_keeps_earlier_provenance(self):
        from core import packs
        pack = packs.load("congress")
        with tempfile.TemporaryDirectory() as t:
            package.write(t, pack, {"laws": [{"number": "1"}]}, {"requests": [{"name": "laws", "endpoint": "laws"}]}, "api")
            package.write(t, pack, {"bill_1": [{"sponsor": "A"}]}, {"requests": [{"name": "bill_1", "endpoint": "bill"}]},
                          "api")
            d = os.path.join(t, "data", "congress")
            req = json.load(open(os.path.join(d, "request.json"), encoding="utf-8"))
            self.assertEqual([x["file"] for x in req["tables"]], ["bill_1.csv"])
            self.assertEqual([x["file"] for e in req["earlier_fetches"] for x in e["tables"]], ["laws.csv"])
            self.assertEqual(req["earlier_fetches"][0]["spec"]["requests"][0]["endpoint"], "laws")
            self.assertIn("laws.csv", open(os.path.join(d, "README.md"), encoding="utf-8").read())
            dd = open(os.path.join(d, "data_dictionary.csv"), encoding="utf-8").read()
            self.assertIn("laws,number", dd)
            self.assertIn("bill_1,sponsor", dd)

    def test_earlier_fetch_keeps_its_truncation_problem(self):
        # a table cut at max_rows stays partial when a later spec fetches other tables into the same folder
        from core import handoff, packs
        pack = packs.load("congress")
        with tempfile.TemporaryDirectory() as t:
            package.write(t, pack, {"acts": [{"number": "1"}], "votes": [{"n": "2"}]},
                          {"requests": [{"name": "acts", "endpoint": "laws"}, {"name": "votes", "endpoint": "laws"}]},
                          "api", notes=["votes: one note"],
                          problems=["acts: stopped at 1 rows (max_rows); the source has more."])
            package.write(t, pack, {"votes": [{"n": "3"}]}, {"requests": [{"name": "votes", "endpoint": "laws"}]}, "api")
            d = os.path.join(t, "data", "congress")
            req = json.load(open(os.path.join(d, "request.json"), encoding="utf-8"))
            e = req["earlier_fetches"][0]
            self.assertEqual([x["file"] for x in e["tables"]], ["acts.csv"])
            self.assertEqual(e["problems"], ["acts: stopped at 1 rows (max_rows); the source has more."])
            self.assertEqual(e["notes"], [])                       # the replaced table's note goes with it
            self.assertIn("**Problem**: acts: stopped at", open(os.path.join(d, "README.md"), encoding="utf-8").read())
            s = handoff.source_summary(t, d)
            self.assertTrue(any("earlier fetch" in p and "acts: stopped at" in p for p in s["problems"]), s)

    def test_hook_conditions(self):
        from core import policy as pol
        P = {"id": "x", "audit_hooks": [
            {"id": "api_notice", "kind": "require_text", "any": ["not endorsed"], "when_route": ["api"], "why": "w"},
            {"id": "prelim", "kind": "require_text", "any": ["preliminary"], "why": "w",
             "when_data": {"glob": "data/x/s.csv", "column": "preliminary"}}]}
        with tempfile.TemporaryDirectory() as t:
            os.makedirs(os.path.join(t, "data", "x"))
            json.dump({"route": "bulk"}, open(os.path.join(t, "data", "x", "request.json"), "w"))
            open(os.path.join(t, "data", "x", "s.csv"), "w").write("v,preliminary\n1,0\n")
            self.assertEqual([s for s, _, _ in pol.run_audit_hooks(P, t, None, {}, html="")], ["PASS", "PASS"])
            json.dump({"route": "api"}, open(os.path.join(t, "data", "x", "request.json"), "w"))
            open(os.path.join(t, "data", "x", "s.csv"), "w").write("v,preliminary\n1,1\n")
            self.assertEqual([s for s, _, _ in pol.run_audit_hooks(P, t, None, {}, html="")], ["FAIL", "FAIL"])
            # when_columns: only when a matching column was fetched (or all columns); an empty file is no file
            Q = {"id": "x", "audit_hooks": [{"id": "cov", "kind": "require_file", "glob": "coverage*.csv",
                                             "when_columns": ["pay"], "why": "w"}]}
            json.dump({"route": "api", "spec": {"columns": ["occupational_series_code"]}},
                      open(os.path.join(t, "data", "x", "request.json"), "w"))
            self.assertEqual(pol.run_audit_hooks(Q, t, None, {}, html="")[0][0], "PASS")
            json.dump({"route": "api", "spec": {"columns": ["annualized_adjusted_basic_pay"]}},
                      open(os.path.join(t, "data", "x", "request.json"), "w"))
            open(os.path.join(t, "coverage.csv"), "w").write("")
            self.assertEqual(pol.run_audit_hooks(Q, t, None, {}, html="")[0][0], "FAIL")
            open(os.path.join(t, "coverage.csv"), "w").write("group,share\nall,0.47\n")
            self.assertEqual(pol.run_audit_hooks(Q, t, None, {}, html="")[0][0], "PASS")
            # the FRED citation: FRED and "retrieved" in either order, not one fixed phrase
            fred = pol.load(os.path.join(SKILL, "sources", "fred"))
            hook = [h for h in fred["audit_hooks"] if h["id"] == "fred_retrieved"]
            R = {"id": "fred", "audit_hooks": hook}
            for txt, want in (("Retrieved October 21, 2026 from FRED.", "PASS"), ("FRED (retrieved 2026-10-21)", "PASS"),
                              ("Source: FRED.", "FAIL")):
                self.assertEqual(pol.run_audit_hooks(R, t, None, {}, html=txt)[0][0], want, txt)

    def test_hook_condition_on_footnote_text(self):
        # a hook can fire on a footnote's text (BLS 2025 annual averages that exclude October)
        from core import policy
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "data", "bls"))
            with open(os.path.join(d, "data", "bls", "bls_series.csv"), "w", encoding="utf-8", newline="") as f:
                f.write("series_id,footnotes\nLUU0204899600,Annual estimates for 2025 are 11-month averages that "
                        "exclude October.\nLNS14000000,\n")
            cond = {"glob": "data/bls/bls_series.csv", "column": "footnotes", "pattern": r"\d+-month average"}
            self.assertTrue(policy._data_flagged(d, cond))
            self.assertFalse(policy._data_flagged(d, dict(cond, pattern="preliminary")))
            # BLS's October 2025 gap matters only to an answer whose BLS facts reach 2025 or FY2026
            from core import packs
            P = packs.load("bls").policy
            with open(os.path.join(d, "data", "bls", "bls_series.csv"), "w", encoding="utf-8", newline="") as f:
                f.write("series_id,footnotes\nLNS14000000,Data unavailable due to the 2025 lapse in appropriations.\n")
            hook = lambda facts, text: [r for r in policy.run_audit_hooks(P, d, None, facts, html=text)  # noqa: E731
                                        if r[1] == "bls_partial_year"][0][0]
            fy26 = {"u": {"value": 4.3, "where": {"fiscal_year": "2026"}, "pack": "bls"}}
            y24 = {"u": {"value": 4.0, "where": {"year": "2024"}, "pack": "bls"}}
            self.assertEqual(hook(fy26, "unemployment averaged 4.3"), "FAIL")
            self.assertEqual(hook(fy26, "an 11-month average"), "PASS")
            self.assertEqual(hook(y24, "unemployment averaged 4.0"), "PASS")

    def test_route_ranks_the_named_source(self):
        from core import packs
        self.assertIn("u-6", packs._tokens("the U-6 rate"))
        top = [r["source"] for r in packs.route("What is the latest U-6 unemployment rate?", 3)]
        self.assertEqual(top[0], "bls")
        top = [r["source"] for r in packs.route("Personal saving rate trend", 3)]
        self.assertEqual(top[0], "bea")                      # "rate" alone must not pull gsa-calc's "... rate" keywords
        # questions that missed their pack in live runs (round 20-24 QA)
        for q, sid in (("Where is the University of Michigan consumer sentiment index now?", "fred"),
                       ("How much has the broad trade-weighted dollar index changed in 2026?", "fred"),
                       ("How much have import prices changed over 12 months, fuel and nonfuel?", "bls")):
            self.assertEqual(packs.route(q, 3)[0]["source"], sid, q)
        # word forms ("earn per week" / "weekly earnings"), a bare number of a phrase ("10" of "10-k") scores nothing
        self.assertEqual(packs._tokens("earn weekly"), packs._tokens("earnings week"))
        self.assertEqual(packs.route("What do women earn per week compared with men?", 3)[0]["source"], "bls")
        why = [m for r in packs.route("the 10-year yield as a share of GDP", 8) for m in r["matched"]]
        self.assertFalse([m for m in why if "one word of '10-k'" in m], why)
        self.assertIn("bea", [r["source"] for r in packs.route("Federal debt as a percent of GDP since 2000", 5)])

    def test_fingerprint_ignores_labels(self):
        a = package.fingerprint({"requests": [{"name": "x", "params": {"a": 1}}], "description": "one"})
        b = package.fingerprint({"requests": [{"name": "x", "params": {"a": 1}}], "description": "two"})
        self.assertEqual(a, b)


class TestTruncation(unittest.TestCase):
    """A row cap must never pass silently: every way of hitting max_rows is flagged."""

    def run_rows(self, n_rows, size, max_rows, kind="offset"):
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        paging = ({"type": "offset", "limit_param": "limit", "offset_param": "offset", "size": size}
                  if kind == "offset" else {"type": "none"})
        eps = {"base_url": "https://example.gov",
               "endpoints": {"q": {"path": "/d.json", "records": "", "paging": paging}}}
        pack = Pack("t", "", P, eps, None)
        data = [{"i": str(i)} for i in range(n_rows)]
        with tempfile.TemporaryDirectory() as t:
            idx = {}
            if kind == "none":
                idx["GET https://example.gov/d.json"] = "all.json"
                with open(os.path.join(t, "all.json"), "w") as f:
                    json.dump(data, f)
            else:                              # answer any limit/offset the client asks for
                for off in range(0, n_rows + size + 1):
                    for lim in range(1, size + 1):
                        name = f"p_{off}_{lim}.json"
                        idx[f"GET https://example.gov/d.json?limit={lim}&offset={off}"] = name
                        with open(os.path.join(t, name), "w") as f:
                            json.dump(data[off:off + lim], f)
            with open(os.path.join(t, "index.json"), "w") as f:
                json.dump(idx, f)
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                c = Client("https://example.gov", name="t")
                return gr.fetch_request(c, eps["endpoints"]["q"], {}, max_rows)

    def test_cap_across_pages(self):
        rows, meta = self.run_rows(7, 3, 5)
        self.assertEqual(len(rows), 5)
        self.assertTrue(meta["truncated"])

    def test_cap_smaller_than_page(self):
        """max_rows below the page size: the client asks for max_rows rows, gets them all, and must still
        flag that more may exist (this was missed before)."""
        rows, meta = self.run_rows(7, 6, 5)
        self.assertEqual(len(rows), 5)
        self.assertTrue(meta["truncated"])

    def test_fewer_rows_than_cap(self):
        rows, meta = self.run_rows(3, 6, 5)
        self.assertEqual(len(rows), 3)
        self.assertFalse(meta["truncated"])

    def test_unpaged_endpoint_cut(self):
        rows, meta = self.run_rows(7, 0, 5, kind="none")
        self.assertEqual(len(rows), 5)
        self.assertTrue(meta["truncated"])
        rows, meta = self.run_rows(5, 0, 5, kind="none")
        self.assertFalse(meta["truncated"])

    def test_cli_reports_partial(self):
        """Through fetch.py: a capped request comes back as status partial with the reason, and its data folder
        is not reused as if complete."""
        sys.path.insert(0, os.path.join(ROOT, "tests"))
        skill_fx = os.path.join(ROOT, "tests", "sources", "cdc", "fixtures", "r001.json")
        if not os.path.exists(skill_fx):
            skill_fx = os.path.join(SKILL, "sources", "cdc", "tests", "fixtures", "r001.json")
        rows = json.load(open(skill_fx, encoding="utf-8"))
        where = "state = 'New York' AND year = '2017'"
        with tempfile.TemporaryDirectory() as t:
            fx = os.path.join(t, "fx")
            os.makedirs(fx)
            import urllib.parse
            q = urllib.parse.urlencode({"$order": "deaths DESC", "$where": where, "$limit": 5, "$offset": 0})
            with open(os.path.join(fx, "index.json"), "w") as f:
                json.dump({f"GET https://data.cdc.gov/resource/bi63-dtpu.json?{q}": "p.json"}, f)
            with open(os.path.join(fx, "p.json"), "w") as f:
                json.dump(rows[:5], f)
            out = os.path.join(t, "out")
            os.makedirs(out)
            sp = os.path.join(out, "spec.json")
            with open(sp, "w") as f:
                json.dump({"requests": [{"name": "ny", "endpoint": "query", "max_rows": 5,
                                         "params": {"dataset": "leading_death", "$where": where, "$order": "deaths DESC"}}]}, f)
            env = {**os.environ, "DATA_ANALYST_FIXTURES": fx}
            p = subprocess.run([sys.executable, os.path.join(SKILL, "scripts", "fetch.py"), "--source", "cdc", sp,
                                "--out", out], capture_output=True, text=True, env=env)
            r = json.loads(p.stdout)
            self.assertEqual(r["status"], "partial", r)
            self.assertIn("stopped at 5 rows", r["truncated"][0])
            p = subprocess.run([sys.executable, os.path.join(SKILL, "scripts", "fetch.py"), "--source", "cdc", sp,
                                "--out", out, "--check"], capture_output=True, text=True, env=env)
            self.assertNotEqual(json.loads(p.stdout)["route"], "reuse_existing")


if __name__ == "__main__":
    unittest.main()


class TestGroupedQueryOrder(unittest.TestCase):
    def test_default_row_order_is_dropped_for_an_aggregate(self):
        """SoQL rejects ORDER BY :id on a grouped query (HTTP 400, live 2026-10); a spec's own $order stays."""
        from types import SimpleNamespace
        from core import generic_rest as gr
        pack = SimpleNamespace(endpoints={"endpoints": {"q": {"path": "/{dataset}.json", "defaults": {"$order": ":id", "$limit": 10},
                                                              "params": {"dataset": {"in": "path", "required": True}}}}})
        _, p, probs = gr.resolve(pack, {"name": "a", "endpoint": "q", "params": {"dataset": "x", "$group": "region"}})
        self.assertNotIn("$order", p)
        self.assertEqual(p["$limit"], 10)                     # other defaults stay
        _, p, _ = gr.resolve(pack, {"name": "b", "endpoint": "q", "params": {"dataset": "x", "$group": "region", "$order": "region"}})
        self.assertEqual(p["$order"], "region")
        _, p, _ = gr.resolve(pack, {"name": "c", "endpoint": "q", "params": {"dataset": "x"}})
        self.assertEqual(p["$order"], ":id")                  # ungrouped queries keep stable paging


class TestMinPageSize(unittest.TestCase):
    def test_page_size_never_below_the_api_minimum(self):
        """regulations.gov refuses page[size] < 5 (HTTP 400, live 2026-10); ask 5, keep only max_rows."""
        from core import generic_rest as gr

        class Resp:
            def __init__(self, n):
                self.n = n

            def json(self):
                return {"data": [{"i": i} for i in range(self.n)]}

        class Client:
            def __init__(self):
                self.sent = []

            def request(self, method, path, q, json_body=None):
                self.sent.append(dict(q))
                return Resp(int(q["per_page"]))
        ep = {"path": "/x", "records": "data",
              "paging": {"type": "page", "page_param": "page", "size_param": "per_page", "size": 100, "min_size": 7}}
        c = Client()
        rows, meta = gr.fetch_request(c, ep, {}, max_rows=3)
        self.assertEqual(c.sent[0]["per_page"], 7)
        self.assertEqual(len(rows), 3)


class TestCatalogParamList(unittest.TestCase):
    def test_a_list_for_a_catalog_param_does_not_crash(self):
        from types import SimpleNamespace
        from core import generic_rest as gr
        pack = SimpleNamespace(endpoints={"endpoints": {"q": {"path": "/x", "params": {"series": {"catalog": True}}}},
                                          "catalog": {"pop": {"id": "POP.TOTAL"}}})
        _, p, _ = gr.resolve(pack, {"name": "a", "endpoint": "q", "params": {"series": ["A.1", "B.2"]}})
        self.assertEqual(p["series"], ["A.1", "B.2"])
        _, p, _ = gr.resolve(pack, {"name": "b", "endpoint": "q", "params": {"series": "pop"}})
        self.assertEqual(p["series"], "POP.TOTAL")


class TestFlagParams(unittest.TestCase):
    def test_flag_is_sent_bare_and_only_when_true(self):
        # an empty value never reaches the URL (the client drops it), so a valueless flag needs its own type
        from core import generic_rest as gr
        ep = {"path": "/items", "params": {"only_open": {"flag": True}, "q": {}}}
        path, query, _ = gr.split(ep, {"only_open": True, "q": "x"})
        self.assertEqual((path, query), ("/items?only_open", {"q": "x"}))
        path, query, _ = gr.split(ep, {"only_open": "false", "q": "x"})
        self.assertEqual(path, "/items")
        path, _, _ = gr.split({"path": "/a?b=1", "params": {"f": {"flag": True}}}, {"f": "true"})
        self.assertEqual(path, "/a?b=1&f")


class TestUnstablePaging(unittest.TestCase):
    """Offset paging over an order the API does not keep: page 2 repeats rows of page 1 and skips others. With the
    endpoint's `unique` column the repeats are dropped and a note says rows may be missing."""

    def run_pages(self, unique, max_rows=None, params=None, default_order=True):
        eps = {"base_url": "https://example.gov", "endpoints": {"q": {
            "path": "/items", "records": "results", "total": "total",
            "params": {"order": {"desc": "x"}},
            **({"defaults": {"order": "id"}} if default_order else {}),
            "truncated_note": {"when_default": "order", "text": "Kept rows are the lowest ids."},
            "paging": {"type": "offset", "limit_param": "limit", "offset_param": "offset", "size": 3},
            **({"unique_key": unique} if unique else {})}}}
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        pack = Pack("t", "", P, eps, None)
        with tempfile.TemporaryDirectory() as t:
            o = "&order=id" if default_order else ""
            json.dump({f"GET https://example.gov/items?limit=3&offset=0{o}": "p1.json",
                       f"GET https://example.gov/items?limit=3&offset=3{o}": "p2.json",
                       f"GET https://example.gov/items?limit=3&offset=6{o}": "p3.json"}, open(os.path.join(t, "index.json"), "w"))
            json.dump({"total": 7, "results": [{"id": "k1"}, {"id": "k2"}, {"id": "k3"}]}, open(os.path.join(t, "p1.json"), "w"))
            json.dump({"total": 7, "results": [{"id": "k3"}, {"id": "k5"}, {"id": "k6"}]}, open(os.path.join(t, "p2.json"), "w"))
            json.dump({"total": 7, "results": [{"id": "k7"}]}, open(os.path.join(t, "p3.json"), "w"))
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                r = {"name": "items", "endpoint": "q", "params": params or {}}
                return gr.fetch(pack, {"requests": [{**r, "max_rows": max_rows} if max_rows else r]})

    def test_repeats_dropped_and_named(self):
        tables, notes = self.run_pages("id")
        self.assertEqual([r["id"] for r in tables["items"]], ["k1", "k2", "k3", "k5", "k6", "k7"])
        self.assertTrue(any("came back twice" in n and "of 7" in n for n in notes), notes)

    def test_truncation_note_says_which_rows_a_cut_keeps(self):
        _, notes = self.run_pages("id", max_rows=3)
        self.assertTrue(any("stopped at 3 rows" in n and "lowest ids" in n for n in notes), notes)

    def test_truncation_note_only_when_the_pack_order_was_sent(self):
        # sent without the pack's order (API order): the cut says nothing about which rows it kept
        _, notes = self.run_pages("id", max_rows=3, default_order=False)
        self.assertTrue(any("stopped at 3 rows" in n for n in notes), notes)
        self.assertFalse(any("lowest ids" in n for n in notes), notes)

    def test_without_a_unique_column_nothing_changes(self):
        tables, notes = self.run_pages(None)
        self.assertEqual(len(tables["items"]), 7)
        self.assertFalse(any("twice" in n for n in notes))
        self.assertFalse(any(gr.INCOMPLETE in n for n in notes), notes)

    def test_repeats_mark_the_table_incomplete(self):
        # rows may be missing: fetch.py must report the table partial, not ok
        _, notes = self.run_pages("id")
        self.assertTrue(any(n.startswith("items" + gr.INCOMPLETE) and "came back twice" in n for n in notes), notes)

    def test_short_page_below_the_reported_total_is_incomplete(self):
        """A server that caps pages below the size asked returns a short first page: the loop ends, but the API's
        total says more rows match. The table must be marked incomplete, never passed off as complete."""
        eps = {"base_url": "https://example.gov", "endpoints": {"q": {
            "path": "/items", "records": "results", "total": "total",
            "paging": {"type": "offset", "limit_param": "limit", "offset_param": "offset", "size": 5}}}}
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        pack = Pack("t", "", P, eps, None)
        with tempfile.TemporaryDirectory() as t:
            json.dump({"GET https://example.gov/items?limit=5&offset=0": "p1.json"},
                      open(os.path.join(t, "index.json"), "w"))
            json.dump({"total": 9, "results": [{"id": "a"}, {"id": "b"}, {"id": "c"}]},
                      open(os.path.join(t, "p1.json"), "w"))
            with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                tables, notes = gr.fetch(pack, {"requests": [{"name": "items", "endpoint": "q"}]})
        self.assertEqual(len(tables["items"]), 3)
        self.assertTrue(any(n.startswith("items" + gr.INCOMPLETE) and "reports 9" in n for n in notes), notes)


    def test_a_short_last_page_that_passes_max_rows_is_a_cut(self):
        """A13: page or cursor paging with no total: pages of 4 and 3 against max_rows 5. Seven rows came, five are
        kept: two were dropped, so the table is cut even though the last page was not full."""
        P = {"id": "t", "title": "T", "auth": {"required": "none", "placement": "none"}, "limits": {},
             "routes": {"api": {"base": "https://example.gov"}}}
        for paging, urls in (
                ({"type": "page", "page_param": "page", "size_param": "n", "size": 4},
                 ("https://example.gov/items?page=1&n=4", "https://example.gov/items?page=2&n=4")),
                ({"type": "cursor", "cursor_param": "c", "next": "next", "size_param": "n", "size": 4},
                 ("https://example.gov/items?n=4", "https://example.gov/items?n=4&c=K"))):
            eps = {"base_url": "https://example.gov", "endpoints": {"q": {
                "path": "/items", "records": "results", "paging": paging}}}
            pack = Pack("t", "", P, eps, None)
            with tempfile.TemporaryDirectory() as t:
                json.dump({f"GET {urls[0]}": "p1.json", f"GET {urls[1]}": "p2.json"},
                          open(os.path.join(t, "index.json"), "w"))
                json.dump({"next": "K", "results": [{"id": i} for i in range(4)]}, open(os.path.join(t, "p1.json"), "w"))
                json.dump({"results": [{"id": i} for i in range(4, 7)]}, open(os.path.join(t, "p2.json"), "w"))
                with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                    tables, notes = gr.fetch(pack, {"requests": [{"name": "items", "endpoint": "q", "max_rows": 5}]})
            self.assertEqual(len(tables["items"]), 5, paging["type"])
            self.assertTrue(any("stopped at 5 rows" in n for n in notes), (paging["type"], notes))
            # exactly max_rows rows and a short last page: nothing was dropped, no cut
            with tempfile.TemporaryDirectory() as t:
                json.dump({f"GET {urls[0]}": "p1.json", f"GET {urls[1]}": "p2.json"},
                          open(os.path.join(t, "index.json"), "w"))
                json.dump({"next": "K", "results": [{"id": i} for i in range(4)]}, open(os.path.join(t, "p1.json"), "w"))
                json.dump({"results": [{"id": 4}]}, open(os.path.join(t, "p2.json"), "w"))
                with mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t}):
                    tables, notes = gr.fetch(pack, {"requests": [{"name": "items", "endpoint": "q", "max_rows": 5}]})
            self.assertEqual(len(tables["items"]), 5)
            self.assertFalse(any("stopped at" in n for n in notes), (paging["type"], notes))


class TestAltUploadNames(unittest.TestCase):
    def test_agency_file_name_matches_the_item(self):
        with tempfile.TemporaryDirectory() as t:
            for n in ("yearly_77_2021 (1).zip", "other.csv"):
                open(os.path.join(t, n), "w").close()
            items = [{"name": "r#1", "filename": "r_1.json", "also_ext": [".csv"],
                      "alt_filenames": ["yearly_77_2021.zip", "yearly_77_2021.csv"]},
                     {"name": "r#2", "filename": "r_2.json", "alt_filenames": ["yearly_77_2022.zip"]}]
            found, missing = manual.match_uploads([t], items)
        self.assertTrue(found["r#1"].endswith("yearly_77_2021 (1).zip"))
        self.assertEqual(missing, ["r_2.json (or yearly_77_2022.zip)"])


class TestPlanCheckRefusedHosts(unittest.TestCase):
    def test_plan_check_runs_the_refused_host_probe(self):
        # --plan --check uses the same std_check as --source --check (bundle=False), so a second host that refuses
        # scripts is found before the fetch, not by it
        import importlib.util
        spec = importlib.util.spec_from_file_location("fetch_cli_r", os.path.join(SKILL, "scripts", "fetch.py"))
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        from core import packs
        pack = packs.load("congress")
        with tempfile.TemporaryDirectory() as t, mock.patch.dict(os.environ, {"DATA_ANALYST_FIXTURES": t,
                                                                              "DATA_GOV_API_KEY": FAKE}), \
                mock.patch.object(pack.adapter, "refused_hosts", lambda s: "host-x: HTTP 403: the host refused"):
            spec = {"requests": [{"name": "b", "endpoint": "bills", "params": {"congress": 118, "billType": "hr"}}]}
            r = cli.std_check(pack, spec, os.path.join(t, "spec.json"), t, "local", False, bundle=False)
        self.assertEqual(r["route"], "manual_download", r)
        self.assertIn("host-x", r["message"])
        self.assertNotIn("manual_bundle", r)                 # the plan writes one bundle for every source
