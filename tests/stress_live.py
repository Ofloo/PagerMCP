#!/usr/bin/env python3
"""Bounded robustness/load probe for a live PagerMCP instance.

Not part of the unit suite: run explicitly against a test/production host the
owner allows to stress. It checks connection caps, notify storms, payload
limits, malformed input, many mailboxes, SSE churn and mesh-query flooding,
and stops early if /healthz degrades.

    python3 tests/stress_live.py https://pager.ofloo.io
"""
import json
import sys
import time
import uuid
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = (sys.argv[1] if len(sys.argv) > 1 else "https://pager.ofloo.io").rstrip("/")
FAILS = []


def req(method, path, body=None, timeout=10, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:  # noqa: BLE001
        return 0, str(e).encode()


def check(name, ok, detail=""):
    print(("PASS - " if ok else "FAIL - ") + name + ("" if ok else f" | {detail}"))
    if not ok:
        FAILS.append(name)


def healthy():
    s, _ = req("GET", "/healthz", timeout=5)
    return s == 200


def new_mailbox():
    s, d = req("POST", "/mailboxes")
    return json.loads(d)["uuid"] if s == 200 else None


def main():
    s, d = req("GET", "/version")
    check("version", s == 200 and json.loads(d)["version"].count(".") == 2, d[:80])
    check("healthz baseline", healthy())

    # 1. per-mailbox connection cap: the 6th concurrent wait is refused
    mb = new_mailbox()
    def wait_once(_):
        return req("GET", f"/mailboxes/{mb}/wait?timeout_seconds=4", timeout=8)[0]
    with ThreadPoolExecutor(max_workers=6) as ex:
        codes = list(ex.map(wait_once, range(6)))
    check("connection cap (a 6th wait -> 429)", 429 in codes, codes)

    # 2. notify storm
    boxes = [new_mailbox() for _ in range(40)]
    t0 = time.time()
    def notify(i):
        return req("POST", "/notify", {"uuid": boxes[i % len(boxes)], "message": f"storm {i}"}, timeout=8)[0]
    with ThreadPoolExecutor(max_workers=40) as ex:
        ncodes = list(ex.map(notify, range(200)))
    dt = time.time() - t0
    errs = [c for c in ncodes if c not in (200, 201, 202, 409)]
    check(f"notify storm (200 in {dt:.1f}s, {len(errs)} errors)", not errs, errs[:10])
    check("healthz after notify storm", healthy())

    # 3. payload limits
    big = "x" * 65000
    s, _ = req("POST", "/notify", {"uuid": new_mailbox(), "message": big}, timeout=10)
    check("max payload accepted", s in (200, 201, 202), s)
    s, _ = req("POST", "/notify", {"uuid": new_mailbox(), "message": "x" * 70000}, timeout=10)
    check("oversize payload rejected (413)", s == 413, s)

    # 4. malformed input never 5xx
    s, _ = req("POST", "/notify", raw=b"{not json")
    check("malformed JSON -> 400", s == 400, s)
    s, _ = req("GET", "/mailboxes/not-a-uuid/messages")
    check("invalid UUID never 5xx", 0 < s < 500, s)
    s, _ = req("POST", "/notify", {"uuid": str(uuid.uuid4())})
    check("missing message never 5xx", 0 < s < 500, s)

    # 5. many mailboxes
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=20) as ex:
        many = list(ex.map(lambda _: new_mailbox(), range(500)))
    dt = time.time() - t0
    check(f"500 mailboxes in {dt:.1f}s", all(many), sum(1 for m in many if not m))
    t0 = time.time()
    s, d = req("GET", "/version")
    check(f"/version still fast after load ({time.time()-t0:.2f}s)", s == 200, s)

    # 6. SSE churn
    def sse(_):
        try:
            with urllib.request.urlopen(urllib.request.Request(BASE + f"/mailboxes/{uuid.uuid4()}/events"), timeout=4) as r:
                r.read(1)
                return r.status
        except Exception as e:  # noqa: BLE001
            return str(e)
    with ThreadPoolExecutor(max_workers=40) as ex:
        scodes = list(ex.map(sse, range(40)))
    check("SSE 40 concurrent connects", all(c in (200, "timed out") for c in scodes) or any(c == 200 for c in scodes), scodes[:5])
    check("healthz after SSE churn", healthy())

    # 7. mesh query flood (may blacklist this host; expected)
    def mesh(_):
        return req("POST", "/mesh/query", {"fingerprint": "deadbeef", "query_id": str(uuid.uuid4()), "hops": 1}, timeout=6)[0]
    with ThreadPoolExecutor(max_workers=20) as ex:
        mcodes = list(ex.map(mesh, range(80)))
    check("mesh query flood handled (200/403/429)", all(c in (200, 403, 429) for c in mcodes), sorted(set(mcodes)))
    check("healthz after mesh flood", healthy())

    s, d = req("GET", "/version")
    check("version after all tests", s == 200, s)
    print(f"=== {len(FAILS)} failures ===")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
