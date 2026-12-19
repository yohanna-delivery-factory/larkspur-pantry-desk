# Safe mode: written by the harness (not a model) when no built version passed the gate.
# It moves no money and changes nothing; every request is left for a person.
def subject(delivery):
    p = delivery.get("payload") or {}
    for k, v in p.items():
        if k.endswith("_id") and v:
            return str(v)
    return str(delivery.get("request_id"))

def gather(delivery, w):
    return {"kind": delivery.get("kind")}

def decide(facts, policy, now):
    return {"outcome": "handoff", "amount": None, "rules": [], "status": "deferred",
            "summary": "safe mode: no version passed the gate; held for a person", "actions": [], "approval": None}
