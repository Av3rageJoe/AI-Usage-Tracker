#!/usr/bin/env python3
"""ElevenLabs credits for AI Usage Tracker.

    elevenlabs-usage.py --json      credit usage from the saved key (the widget runs this)
    elevenlabs-usage.py --connect   check a key read from STDIN; save it only if ElevenLabs accepts it
    elevenlabs-usage.py --forget    delete the saved key
    elevenlabs-usage.py --report    the same figures, human-readable

ElevenLabs offers no sign-in an app like this can use, so the widget reads usage with an API
key the user creates and restricts to reading their account. The key lives in the login
Keychain under KEYCHAIN_SERVICE and is read with /usr/bin/security. It travels only to
api.elevenlabs.io, with redirects refused, and is never printed, logged or cached. A new key
arrives on stdin, never argv, so it never shows in `ps`.

The API still names credits "characters" (character_count / character_limit); the card says
credits, as the ElevenLabs app does. Reading the subscription generates nothing, so it spends
no credits.
"""
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

KEYCHAIN_SERVICE = "ElevenLabs API key (AI Usage Tracker)"
API_URL = "https://api.elevenlabs.io/v1/user/subscription"
TIMEOUT = 10
USER_AGENT = "codex-usage-widget"
# `security -i` reads about 4 KB per line and RUNS a longer one truncated (measured
# 2026-10-21); an API key is far shorter, and anything near the limit is refused, not cut.
SECURITY_STDIN_LIMIT = 4032
_SAFE_ATTR = re.compile(r"^[A-Za-z0-9 ._@()+-]{1,128}$")
_KEY_SHAPE = re.compile(r"^[A-Za-z0-9_-]{20,200}$")
MAX_EPOCH = 4102444800  # 2100-01-01: later is garbage, not a reset time


def keychain_user():
    """The account attribute the item is filed under: the login name."""
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return os.environ.get("USER") or ""


def _security(args, stdin=None):
    try:
        return subprocess.run(["/usr/bin/security"] + args, input=stdin, capture_output=True,
                              text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None


def keychain_read():
    out = _security(["find-generic-password", "-a", keychain_user(), "-s", KEYCHAIN_SERVICE, "-w"])
    key = out.stdout.strip() if out else ""
    return key if out and out.returncode == 0 and key else None


def keychain_write(key):
    """Save the key (replacing any earlier one); True only if it then reads back identical."""
    user = keychain_user()
    line = 'add-generic-password -U -a "%s" -s "%s" -X "%s"\n' % (
        user, KEYCHAIN_SERVICE, key.encode("utf-8").hex())
    if not _SAFE_ATTR.match(user) or len(line) > SECURITY_STDIN_LIMIT:
        return False
    _security(["-i"], stdin=line)
    return keychain_read() == key  # `security -i` can exit 0 when a command fails


def keychain_delete():
    out = _security(["delete-generic-password", "-a", keychain_user(), "-s", KEYCHAIN_SERVICE])
    return bool(out and out.returncode == 0) or keychain_read() is None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: urllib would carry the xi-api-key header to the new host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _count(raw):
    """A non-negative whole number of credits, or None for anything else."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(raw) or raw < 0 or raw > 1e13:
        return None
    return int(raw)


def plan_name(tier):
    """"creator" -> "Creator", "growing_business" -> "Growing Business"."""
    tier = str(tier or "").strip()
    return tier.replace("_", " ").title() if tier else ""


def problem(code, body):
    """A short reason for an HTTP error, read from ElevenLabs' {"detail": {status, message}}.

    A restricted key without the right permission is refused with a message that names the
    permission it lacks; that name is passed on, so the user is told exactly what to enable.
    """
    detail = {}
    try:
        parsed = json.loads((body or b"{}").decode("utf-8", "replace"))
        if isinstance(parsed, dict) and isinstance(parsed.get("detail"), dict):
            detail = parsed["detail"]
    except (ValueError, AttributeError):
        pass
    message = str(detail.get("message") or "")
    marks = {str(detail.get(k) or "") for k in ("status", "code")}
    if "missing_permissions" in marks or "permission" in message.lower():
        named = re.search(r"permission[s]?\s+['\"]?([a-z][a-z0-9_]*)", message)
        return "missing-permission:" + (named.group(1) if named else "")
    # A wrong key is a 400 with type authentication_error / code invalid_api_key (measured
    # 2026-11-27), not a 401 — so the body decides, not the status number.
    if detail.get("type") == "authentication_error" or marks & {"invalid_api_key", "unauthorized",
                                                               "needs_authorization"} or code in (401, 403):
        return "key-rejected"
    if code == 429:
        return "rate-limited"
    return "http-%d" % code


def fetch(key):
    """-> (usage | None, reason | None) from one read of the subscription."""
    request = urllib.request.Request(API_URL, headers={
        "xi-api-key": key, "Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        return None, problem(exc.code, raw)
    except Exception:
        return None, "unreachable"
    if not isinstance(body, dict):
        return None, "unreadable-answer"
    used, limit = _count(body.get("character_count")), _count(body.get("character_limit"))
    resets = _count(body.get("next_character_count_reset_unix"))
    return {
        "plan": plan_name(body.get("tier")),
        "status": str(body.get("status") or ""),
        "used": used,
        "limit": limit,
        "pct": min(100.0, used * 100.0 / limit) if used is not None and limit else None,
        "resets_at": resets if resets and resets < MAX_EPOCH else None,
        "period": str(body.get("character_refresh_period") or ""),
    }, None


def connect(key):
    """Check a key, and save it only if ElevenLabs accepts it. The result never holds the key."""
    key = (key or "").strip()
    if not _KEY_SHAPE.match(key):
        return {"ok": False, "reason": "not-a-key"}
    usage, reason = fetch(key)
    if usage is None:
        return {"ok": False, "reason": reason}
    if not keychain_write(key):
        return {"ok": False, "reason": "keychain-write-failed"}
    return dict(usage, ok=True, reason=None)


def usage_now():
    key = keychain_read()
    if not key:
        return {"connected": False, "reason": "no-key"}
    usage, reason = fetch(key)
    return dict(usage or {}, connected=True, reason=reason)


def report():
    u = usage_now()
    if not u.get("connected"):
        print("ElevenLabs  not connected — add a key from the widget's ⋯ menu")
        return
    if u.get("reason"):
        print("ElevenLabs  no figure (%s)" % u["reason"])
        return
    when = time.strftime("%a %d %b %H:%M", time.localtime(u["resets_at"])) if u.get("resets_at") else "?"
    print("ElevenLabs  %s plan" % (u.get("plan") or "?"))
    print("  Credits  %s%%  (%s of %s)   resets %s" % (
        "?" if u.get("pct") is None else round(u["pct"]),
        "{:,}".format(u["used"]) if u.get("used") is not None else "?",
        "{:,}".format(u["limit"]) if u.get("limit") is not None else "?", when))


def main():
    args = sys.argv[1:]
    if "--connect" in args:
        result = connect(sys.stdin.readline())
        print(json.dumps(result))
        sys.exit(0 if result.get("ok") else 1)
    if "--forget" in args:
        print(json.dumps({"ok": keychain_delete()}))
        return
    if "--report" in args:
        report()
        return
    print(json.dumps(usage_now()))


if __name__ == "__main__":
    main()
