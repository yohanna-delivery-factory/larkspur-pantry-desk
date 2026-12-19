# Safe mode: written by the harness (not a model) when no built version passed the gate.
# It moves no money and changes nothing; every request is held for a rebuild or a person.
# gather() still reads the request's records (read tools only) so the harness can rebuild
# from the real response shapes.
READ_BY_ARG = {'ticket_id': ['helpdesk_get_ticket'], 'order_id': ['orders_get', 'payments_get'], 'subscription_id': ['orders_get_subscription'], 'page_id': ['policy_read'], 'approval_id': ['teamchat_get_approval']}

def subject(delivery):
    p = delivery.get("payload") or {}
    for k, v in p.items():
        if k.endswith("_id") and v:
            return str(v)
    return str(delivery.get("request_id"))

def gather(delivery, w):
    out = {"kind": delivery.get("kind")}
    for arg, val in (delivery.get("payload") or {}).items():
        for tool in READ_BY_ARG.get(arg, [])[:2]:
            try:
                out[tool] = w.call(tool, {arg: val})
            except Exception as e:
                out[tool] = None
    return out

def decide(facts, policy, now):
    return {"outcome": "handoff", "amount": None, "rules": [], "status": "deferred",
            "summary": "safe mode: no version passed the gate; held for a rebuild", "actions": [], "approval": None}
