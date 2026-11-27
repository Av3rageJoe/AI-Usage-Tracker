#!/usr/bin/env python3
"""Proof that elevenlabs-usage.py reads credits correctly and handles the key safely.

Hermetic: a local fake ElevenLabs server and an in-memory Keychain. No real key, no network.

    /usr/bin/python3 tests/elevenlabs_usage_test.py [path-to-elevenlabs-usage.py]
"""
import http.server, importlib.util, json, os, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "..", "scripts", "elevenlabs-usage.py")
fails, passes = [], []
GOOD = "sk_" + "a1b2c3d4" * 6


def check(name, cond, detail=""):
    (passes if cond else fails).append(name)
    print(("  \033[32m✓\033[0m " if cond else "  \033[31m✗\033[0m ") + name
          + (("  — " + str(detail)) if detail and not cond else ""))


class Server:
    def __init__(self):
        self.requests, self.reply = [], None
        owner = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                owner.requests.append({"path": self.path, "key": self.headers.get("xi-api-key")})
                code, payload, headers = owner.reply(self.headers.get("xi-api-key"))
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]


api, thief = Server(), Server()
RESET = int(time.time()) + 12 * 86400


def subscription(key):
    if key != GOOD:  # ElevenLabs' real answer to a wrong key (measured 2026-11-27): a 400
        return 400, {"detail": {"type": "authentication_error", "code": "invalid_api_key",
                                "message": "API key is invalid.", "status": "invalid_api_key"}}, None
    return 200, {"tier": "creator", "status": "active", "character_count": 37214,
                 "character_limit": 100000, "next_character_count_reset_unix": RESET,
                 "character_refresh_period": "monthly_period"}, None


def fresh():
    spec = importlib.util.spec_from_file_location("el_%d" % time.time_ns(), SRC)
    el = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(el)
    el.API_URL = api.url + "/v1/user/subscription"
    el.store, el.writes = {}, []
    el.keychain_read = lambda: el.store.get("key")

    def write(key):
        el.writes.append(key)
        el.store["key"] = key
        return True

    el.keychain_write = write
    el.keychain_delete = lambda: el.store.pop("key", None) is not None or True
    return el


print("=== no key: nothing is asked of ElevenLabs ===")
el = fresh(); api.requests.clear(); api.reply = subscription
u = el.usage_now()
check("reports not connected", u == {"connected": False, "reason": "no-key"}, u)
check("and makes no request", not api.requests)

print("\n=== a saved key reads the plan's credits ===")
el = fresh(); el.store["key"] = GOOD; api.requests.clear(); api.reply = subscription
u = el.usage_now()
check("sends the key in the xi-api-key header, to the subscription endpoint",
      api.requests and api.requests[0]["key"] == GOOD
      and api.requests[0]["path"] == "/v1/user/subscription", api.requests)
check("credits used, limit and percentage", (u.get("used"), u.get("limit"), round(u.get("pct") or 0, 1))
      == (37214, 100000, 37.2), u)
check("plan name and reset time", u.get("plan") == "Creator" and u.get("resets_at") == RESET, u)
check("the output never contains the key", GOOD not in json.dumps(u))

print("\n=== connecting checks the key before saving it ===")
el = fresh(); api.requests.clear(); api.reply = subscription
r = el.connect(GOOD + "\n")
check("a good key is accepted and saved", r.get("ok") and el.writes == [GOOD], r)
check("the result shows the plan but never the key", r.get("plan") == "Creator" and GOOD not in json.dumps(r))
el = fresh(); api.requests.clear()
r = el.connect("sk_" + "z" * 40)
check("a key ElevenLabs refuses is reported", r == {"ok": False, "reason": "key-rejected"}, r)
check("and is NOT saved", not el.writes)
el = fresh(); api.requests.clear()
r = el.connect("hello there")
check("something that is not a key is refused before any request",
      r == {"ok": False, "reason": "not-a-key"} and not api.requests and not el.writes, r)

el = fresh(); el.store["key"] = "sk_" + "y" * 40
api.reply = lambda k: (401, {"detail": {"type": "authentication_error", "code": "unauthorized"}}, None)
check("a 401 refusal is 'key-rejected' too", el.usage_now().get("reason") == "key-rejected")
api.reply = subscription

print("\n=== a key missing a permission names the one it needs ===")
el = fresh(); el.store["key"] = GOOD
api.reply = lambda k: (401, {"detail": {"status": "missing_permissions", "message":
                       "The API key you used is missing the permission user_read to execute this operation."}}, None)
u = el.usage_now()
check("reason carries the permission ElevenLabs named", u.get("reason") == "missing-permission:user_read", u)
r = el.connect(GOOD)
check("and connecting with it saves nothing", r.get("reason") == "missing-permission:user_read" and not el.writes, r)

print("\n=== failures are reported, never guessed ===")
el = fresh(); el.store["key"] = GOOD
api.reply = lambda k: (429, {"detail": {"status": "too_many_requests"}}, None)
check("a 429 is 'rate-limited'", el.usage_now().get("reason") == "rate-limited")
el.API_URL = "http://127.0.0.1:9/v1/user/subscription"  # nothing listens on port 9
check("no server is 'unreachable'", el.usage_now().get("reason") == "unreachable")

print("\n=== a redirect never carries the key elsewhere ===")
el = fresh(); el.store["key"] = GOOD; thief.requests.clear()
api.reply = lambda k: (302, {}, {"Location": thief.url + "/steal"})
u = el.usage_now()
check("nothing reaches the redirect target", not thief.requests, thief.requests)
check("and no figure is claimed", u.get("pct") is None and u.get("reason") == "http-302", u)

print("\n=== hostile numbers become no figure, not a crash or a lie ===")
el = fresh(); el.store["key"] = GOOD
api.reply = lambda k: (200, {"tier": "pro", "character_count": -5, "character_limit": 1e300,
                             "next_character_count_reset_unix": 10 ** 15}, None)
u = el.usage_now()
check("negative / huge counts are dropped", u.get("used") is None and u.get("limit") is None and u.get("pct") is None, u)
check("an absurd reset time is dropped", u.get("resets_at") is None, u)
api.reply = lambda k: (200, {"tier": "pro", "character_count": 500, "character_limit": 0}, None)
check("a zero limit gives no percentage (no division by zero)", el.usage_now().get("pct") is None)

api.srv.shutdown(); thief.srv.shutdown()
print("\n%d passed, %d failed" % (len(passes), len(fails)))
if fails:
    print("FAILED: " + "; ".join(fails))
sys.exit(1 if fails else 0)
