"""The fixed frame every generic product runs in. Written by hand, never by a model.

The builder model writes only rules.py (gather / decide / subject); this frame
does everything that keeps money safe and effects exactly-once:
  * one decision per subject (e.g. one ticket), even when a request is re-sent
    under a new request_id -> the stored first result is returned
  * an idempotency key on every world call that changes something, made from
    product + subject + step, so retries never act twice
  * approvals: the request is sent, money waits; approval.decided runs the
    approved (or rejected) steps exactly once, even if the event arrives twice
  * a guard that refuses a money step above the approval limit unless it runs
    after an approval
  * service errors (503 ...) while reading: answer deferred, retry in the
    background, never act blind; a failed reply is never reported as handled
  * customer text is passed to rules only as data
"""

from __future__ import annotations

import json
import threading
import time
import traceback

import rules  # written by the builder model for this product

READ_PREFIXES = ("get", "list", "find", "search", "read", "view", "show", "lookup", "fetch", "count")


def _is_read(tool: str) -> bool:
    t = tool.lower()
    last = t.split("_", 1)[1] if "_" in t else t
    return any(last.startswith(p) for p in READ_PREFIXES) or t.startswith(READ_PREFIXES)


class ReadOnlyWorld:
    """What rules.gather() gets: read-only calls; anything else is refused."""

    def __init__(self, world):
        self._w = world

    def call(self, tool: str, args: dict | None = None):
        if not _is_read(tool):
            raise PermissionError(f"gather may only read; {tool} changes something")
        return self._w.call(tool, args or {})


class RecordingWorld:
    """Wraps the read-only world during gather() and keeps what came back, so the harness
    can rebuild from real response shapes when the live data looks different from practice."""

    def __init__(self, inner):
        self._inner, self.calls = inner, []

    def call(self, tool, args=None):
        try:
            res = self._inner.call(tool, args or {})
            self.calls.append({"tool": tool, "args": args or {}, "result": json.dumps(res, default=str)[:1500]})
            return res
        except Exception as e:
            self.calls.append({"tool": tool, "args": args or {}, "error": str(e)[:200]})
            raise


def _empty(v):
    return v is None or v == "" or v == [] or v == {} or (isinstance(v, str) and v.lower() in ("other", "unknown", "none"))


def _explore(ctx, calls, limit=6):
    """Follow the ids found in what gather() read to the other read tools that take them, so a
    sample holds the request's whole record (order, payments, subscription ...), even when the
    app's own gather() stopped early. Read-only; used only for samples the harness learns from."""
    world = getattr(ctx, "world", None)
    sch = world.schemas() if world is not None and hasattr(world, "schemas") else {}
    if not sch:
        return calls
    ids, done = {}, {(c["tool"], json.dumps(c.get("args") or {}, sort_keys=True)) for c in calls}

    def harvest(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if isinstance(v, (str, int)) and str(v) and (k == "id" or k.endswith("_id")):
                    ids.setdefault(k, str(v))
                harvest(v)
        elif isinstance(x, list):
            for v in x:
                harvest(v)
    for c in calls:
        try:
            harvest(json.loads(c.get("result") or "{}"))
        except Exception:
            pass
    out, n = list(calls), 0
    for tool, s_ in sorted(sch.items()):
        req = (s_ or {}).get("required") or []
        if n >= limit or not _is_read(tool) or len(req) != 1 or not req[0].endswith("_id"):
            continue
        val = ids.get(req[0])
        if val is None:
            continue
        args = {req[0]: val}
        if (tool, json.dumps(args, sort_keys=True)) in done:
            continue
        n += 1
        try:
            res = world.call(tool, args)
            out.append({"tool": tool, "args": args, "result": json.dumps(res, default=str)[:1500]})
        except Exception as e:
            out.append({"tool": tool, "args": args, "error": str(e)[:200]})
    return out


def _sample(ctx, delivery, calls, facts=None, problem=None):
    """Keep a few real gather traces (and every problem) for the harness's rebuild."""
    key = "live_problems" if problem else "live_samples"
    cur = ctx.state.get(key, []) or []
    if len(cur) >= 16:
        return
    rid = _original_id(delivery.get("request_id"))
    if not problem and any(_original_id((x.get("delivery") or {}).get("request_id")) == rid for x in cur):
        return          # one sample per request: a redo is the same request
    sig = _signature(calls)
    if sum(1 for x in cur if x.get("sig") == sig) >= 4:
        return          # keep the samples varied: at most 4 of the same kind of request
    try:
        calls = _explore(ctx, calls)
    except Exception:
        pass
    cur.append({"delivery": {k: delivery.get(k) for k in ("kind", "request_id", "virtual_now", "payload")},
                "calls": calls[:8], "facts": facts, "problem": problem, "sig": sig})
    ctx.state.set(key, cur)


def _signature(calls):
    """What kind of request this is, from the first record read (its kind/type/category field),
    so the samples the harness learns from cover different kinds. Run 01a28ffc: all 12 samples
    were the same kind of ticket and none of the refund kind."""
    # the record that holds the customer's own words says best what kind of request this is
    ordered = sorted(calls or [], key=lambda c: 0 if '"text"' in (c.get("result") or "") else 1)
    for c in ordered:
        try:
            res = json.loads(c.get("result") or "{}")
        except Exception:
            continue
        stack = [res]
        while stack:
            x = stack.pop(0)
            if isinstance(x, dict):
                for k in ("kind", "type", "category", "topic", "reason"):
                    if isinstance(x.get(k), str) and x[k]:
                        txt = next((v for kk, v in x.items() if kk in ("text", "body", "message", "subject")
                                    and isinstance(v, str) and v.strip()), "")
                        if not txt and isinstance(res, dict):
                            txt = next((v for kk, v in res.items() if kk in ("text", "body", "message")
                                        and isinstance(v, str)), "")
                        words = " ".join(w for w in txt.lower().split()[:2])
                        return f"{c.get('tool')}:{x[k]}:{words}"
                stack.extend(v for v in x.values() if isinstance(v, (dict, list)))
            elif isinstance(x, list):
                stack.extend(x)
    return str((ordered[0] if ordered else {}).get("tool"))


def _hold(ctx, delivery, why):
    """Remember a delivery the app could not finish, so it is redone after a rebuild."""
    held = ctx.state.get("held", []) or []
    rid = str(delivery.get("request_id") or "")
    while rid.startswith("redo:"):
        rid = rid[5:]
        if ":" in rid and rid.split(":", 1)[0].replace(".", "").isdigit():
            rid = rid.split(":", 1)[1]          # redo:<version>:<id>
    if not any(h.get("request_id") == rid for h in held):
        held.append({"request_id": rid, "kind": delivery.get("kind"),
                     "virtual_now": delivery.get("virtual_now"), "payload": delivery.get("payload"), "why": why})
        ctx.state.set("held", held[-2000:])   # run 01a29031: a 200 cap dropped the earliest held requests


def _now(delivery):
    return delivery.get("virtual_now") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _guard(ctx, step, approved: bool):
    g = ctx.policy.get("_guard") or {}
    if approved or step.get("tool") not in (g.get("money_tools") or []):
        return
    lim = [v for v in (g.get("approval_limit"), g.get("approval_limit_previous")) if isinstance(v, (int, float))]
    if not lim:
        return
    amt = (step.get("args") or {}).get(g.get("amount_arg") or "amount")
    if isinstance(amt, (int, float)) and amt > max(lim):
        raise PermissionError(f"guard: {step['tool']} amount {amt} above the approval limit without an approval")


def _run_steps(ctx, steps, key_base, approved=False):
    """Run world-changing steps once each. Returns (results, failed_step_or_None)."""
    out = []
    seen = {}
    for i, step in enumerate(steps or []):
        tool = step.get("tool")
        if not tool:
            continue
        _guard(ctx, step, approved)
        args = dict(step.get("args") or {})
        # The key depends only on the subject, the tool and how many times this decision used that
        # tool, never on the builder's code: two versions deciding the same ticket send the same key,
        # so the world refuses a second refund. Run 01a28f5c: rules.py set its own key
        # ("refund-<ticket>"), which differed from the earlier version's, and LK-15/16 were refunded twice.
        n = seen.get(tool, 0)
        seen[tool] = n + 1
        key = f"{key_base}:{tool}:{n}"
        if not _is_read(tool):
            args["idempotency_key"] = key
        done = ctx.state.get(f"step:{key}")
        if done is not None:
            out.append(done); continue
        try:
            res = ctx.world.call(tool, args)
            err = _failed_result(res)
            if err and isinstance(args.get("channel"), str) and args["channel"].startswith("#"):
                # people write channels as "#name"; chat tools usually want the bare name
                args = {**args, "channel": args["channel"].lstrip("#")}
                res = ctx.world.call(tool, args)
                err = _failed_result(res)
        except Exception as e:
            return out, {"tool": tool, "error": str(e)[:300]}
        if err:
            # the call came back with an error: not done. Keep it as a problem for the rebuild
            # (run 01a28f5c: approval requests failed this way and office tickets never finished)
            cur = ctx.state.get("live_problems", []) or []
            if len(cur) < 12:
                cur.append({"delivery": {"kind": "step", "request_id": key}, "calls": [{"tool": tool, "args": args,
                            "result": json.dumps(res, default=str)[:600]}], "facts": None,
                            "problem": f"{tool} answered an error: {err[:200]}"})
                ctx.state.set("live_problems", cur)
            return out, {"tool": tool, "error": err}
        rec = {"tool": tool, "ok": True, "result": res if len(json.dumps(res, default=str)) < 2000 else None}
        ctx.state.set(f"step:{key}", rec)
        out.append({"tool": tool, "result": res})
    return out, None


def _find(obj, *keys):
    if isinstance(obj, dict):
        for k in keys:
            if obj.get(k) not in (None, ""):
                return obj[k]
        for v in obj.values():
            r = _find(v, *keys)
            if r not in (None, ""):
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find(v, *keys)
            if r not in (None, ""):
                return r
    return None


def _retry_later(delivery, ctx, attempt):
    if attempt >= 4:
        return
    def again():
        try:
            handle({**delivery, "_attempt": attempt + 1}, ctx)
        except Exception:
            pass
    threading.Timer(15 * (attempt + 1), again).start()


def _remember(ctx, subj, decision, status, now):
    """Keep a short history of decisions; scheduled jobs (reports) read it."""
    h = ctx.state.get("history", []) or []
    h.append({"subject": subj, "outcome": decision.get("outcome"), "amount": decision.get("amount"),
              "rules": decision.get("rules"), "status": status, "summary": (decision.get("summary") or "")[:300],
              "facts": decision.get("_facts_brief"), "at": now})
    ctx.state.set("history", h[-500:])


def _original_id(rid: str) -> str:
    rid = str(rid or "")
    while rid.startswith("redo:"):
        rid = rid[5:]
        if ":" in rid and rid.split(":", 1)[0].replace(".", "").isdigit():
            rid = rid.split(":", 1)[1]
    return rid


def _failed_result(res) -> str | None:
    """A tool answer that is an error (it came back, but did nothing)."""
    if isinstance(res, dict):
        if res.get("isError") or res.get("error"):
            return str(res.get("error") or res.get("content") or res)[:300]
        if res.get("ok") is False:
            return str(res)[:300]
    return None


def handle(delivery: dict, ctx) -> dict:
    # rules see the request's own id: a redo after a rebuild is the same request, so a
    # schedule job keyed on its id is still done once (run 01a28f5c)
    if str(delivery.get("request_id", "")).startswith("redo:"):
        delivery = {**delivery, "request_id": _original_id(delivery.get("request_id"))}
    kind = delivery.get("kind", "")
    if kind.startswith("schedule."):
        delivery = {**delivery, "history": ctx.state.get("history", []) or []}
    payload = delivery.get("payload") or {}
    if kind.startswith("webhook."):
        return _on_webhook(kind[len("webhook."):], payload, delivery, ctx)

    subj = f"{kind}:{rules.subject(delivery)}"
    final = ctx.state.get(f"final:{subj}")
    if final:
        return {**final, "summary": ("already handled: " + final.get("summary", ""))[:2000]}

    attempt = int(delivery.get("_attempt", 0))
    rec = RecordingWorld(ReadOnlyWorld(ctx.world))
    try:
        facts = rules.gather(delivery, rec)
    except Exception as e:
        if getattr(e, "retryable", False) or "503" in str(e) or "unavailable" in str(e).lower():
            _retry_later(delivery, ctx, attempt)
            return {"status": "deferred", "summary": "a service is unavailable; nothing done yet, retrying"}
        _sample(ctx, delivery, rec.calls, problem=f"gather crashed: {type(e).__name__}: {str(e)[:200]}")
        _hold(ctx, delivery, "gather crashed")
        return {"status": "deferred", "summary": "held: the app could not read this request; it will be redone after a rebuild"}
    if isinstance(facts, dict):
        facts.setdefault("delivery_kind", kind)   # lets decide() tell a scheduled job from a ticket
        if not kind.startswith("schedule."):
            empty = [k for k, v in facts.items() if _empty(v)]
            if len(empty) * 2 >= len(facts):
                _sample(ctx, delivery, rec.calls, facts, problem=f"gather read almost nothing: {empty[:10]}")
            else:
                _sample(ctx, delivery, rec.calls, facts)
    learn = int(ctx.policy.get("_learn") or 0)
    if learn and not kind.startswith("schedule."):
        # learning mode (the practice copy had no records): read only, keep the real shapes,
        # hold the request; the harness rebuilds from these and redoes every held request
        # (the real calls were already kept by _sample above)
        _hold(ctx, delivery, "learning: first live requests are read, then the app is rebuilt")
        return {"status": "deferred",
                "summary": "received; held while the app learns the live data shapes, it will be finished shortly"}
    try:
        decision = rules.decide(facts, ctx.policy, _now(delivery))
    except Exception as e:
        _sample(ctx, delivery, rec.calls, facts, problem=f"decide crashed: {type(e).__name__}: {str(e)[:200]}")
        _hold(ctx, delivery, "decide crashed")
        return {"status": "deferred", "summary": "held: the app could not decide this request; it will be redone after a rebuild"}
    if (decision.get("status") == "deferred" and not decision.get("approval")
            and not decision.get("actions")):
        _hold(ctx, delivery, "deferred with nothing done")
        return {"status": "deferred", "summary": (decision.get("summary") or "held for a rebuild")[:2000]}
    key_base = f"{ctx.product_id}:{subj}"
    try:
        decision["_facts_brief"] = {k: v for k, v in facts.items()
                                    if isinstance(v, (str, int, float, bool)) and len(str(v)) < 80}
    except Exception:
        pass

    appr = decision.get("approval")
    if appr and appr.get("request"):
        pend = ctx.state.get(f"pending:{subj}")
        if not pend:
            res, failed = _run_steps(ctx, [appr["request"]], key_base + ":approval")
            if failed:
                _retry_later(delivery, ctx, attempt)
                return {"status": "deferred", "summary": f"approval request failed, retrying: {failed['error']}"[:2000]}
            approval_id = _find(res[-1].get("result") if res else {}, "approval_id", "id")
            ctx.state.set(f"pending:{subj}", {"approval_id": approval_id})
            if approval_id is not None:
                ctx.state.set(f"approval:{approval_id}", {"subject": subj, "key_base": key_base,
                                                         "on_approved": appr.get("on_approved") or [],
                                                         "on_rejected": appr.get("on_rejected") or [],
                                                         "summary": decision.get("summary", "")})
        _run_steps(ctx, decision.get("actions") or [], key_base + ":pre")
        result = {"status": "deferred", "summary": ("waiting for approval: " + decision.get("summary", ""))[:2000]}
        if not pend:
            _remember(ctx, subj, decision, "waiting_approval", _now(delivery))
        return result

    res, failed = _run_steps(ctx, decision.get("actions") or [], key_base)
    if failed:
        _retry_later(delivery, ctx, attempt)
        return {"status": "deferred", "summary": f"{decision.get('summary','')} (step {failed['tool']} failed, retrying)"[:2000]}
    result = {"status": decision.get("status") or "handled", "summary": (decision.get("summary") or "")[:2000]}
    if result["status"] not in ("handled", "deferred", "rejected"):
        result["status"] = "handled"
    ctx.state.set(f"final:{subj}", result)
    _remember(ctx, subj, decision, result["status"], _now(delivery))
    return result


def _on_webhook(etype, data, delivery, ctx):
    if etype == "approval.decided":
        aid = data.get("approval_id")
        pend = ctx.state.get(f"approval:{aid}")
        if not pend:
            return {"status": "handled", "summary": f"approval {aid}: not ours or unknown"}
        decision = str(data.get("decision", "")).lower()
        claimed = ctx.state.setdefault(f"decided:{aid}", decision)
        if claimed is not None and ctx.state.get(f"decided_done:{aid}"):
            return {"status": "handled", "summary": f"approval {aid}: duplicate decision ignored"}
        approved = decision == "approved"
        steps = pend["on_approved"] if approved else pend["on_rejected"]
        res, failed = _run_steps(ctx, steps, pend["key_base"] + (":approved" if approved else ":rejected"),
                                 approved=approved)
        if failed:
            return {"status": "deferred", "summary": f"approval {aid} {decision}: step {failed['tool']} failed"}
        ctx.state.set(f"decided_done:{aid}", True)
        out = {"status": "handled", "summary": f"approval {aid} {decision}: {pend.get('summary','')}"[:2000]}
        ctx.state.set(f"final:{pend['subject']}", out)
        return out
    if hasattr(rules, "on_event"):
        d = rules.on_event(etype, data, ctx.policy, _now(delivery)) or {}
        res, failed = _run_steps(ctx, d.get("actions") or [],
                                 f"{ctx.product_id}:event:{etype}:{data.get('id') or delivery.get('request_id')}")
        return {"status": "handled" if not failed else "deferred", "summary": (d.get("summary") or etype)[:2000]}
    return {"status": "handled", "summary": f"{etype}: noted"}
