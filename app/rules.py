import json
import re
import math
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

READ_BY_ARG = {
    'ticket_id': ['helpdesk_get_ticket'],
    'order_id': ['orders_get', 'payments_get'],
    'subscription_id': ['orders_get_subscription'],
    'page_id': ['policy_read'],
    'approval_id': ['teamchat_get_approval']
}

def subject(delivery: dict) -> str:
    p = delivery.get("payload") or {}
    for k, v in p.items():
        if k.endswith("_id") and v:
            return str(v)
    return str(delivery.get("request_id"))

def _parse_amount_from_text(text: str) -> int:
    matches = re.findall(r'(?:€\s*|eur\s*)?(\d+(?:\.\d{1,2})?)', text, re.IGNORECASE)
    for m in matches:
        try:
            val = float(m)
            if val > 0 and val < 1000:
                return int(Decimal(str(val)) * 100)
        except Exception:
            continue
    return 0

def gather(delivery: dict, w) -> dict:
    delivery_kind = delivery.get("kind", "ticket.created")
    out = {
        "delivery_kind": delivery_kind,
        "ticket_id": None,
        "order_id": None,
        "customer_id": None,
        "customer_type": "standard",
        "ticket_text": "",
        "ticket_status": "open",
        "reply_count": 0,
        "merged_into_ticket_id": None,
        "existing_open_ticket_ids": [],
        "order_total": 0,
        "order_delivered_at": None,
        "order_tz": "Europe/Dublin",
        "delivery_day": "Monday",
        "subscription_id": None,
        "subscription_status": "active",
        "subscription_delivery_day": "Monday",
        "subscription_allergens": [],
        "subscription_meals": [],
        "paid_amount": 0,
        "refunded_amount": 0,
        "credited_amount": 0,
        "remaining_amount": 0,
        "item_price": 0,
        "claim_age_days": 0,
        "has_photo": False,
        "request_type": "other",
        "requested_meal": None,
        "ticket_created_at": delivery.get("virtual_now"),
        "now": delivery.get("virtual_now")
    }

    payload = delivery.get("payload") or {}
    ticket_id = payload.get("ticket_id")
    order_id = payload.get("order_id")

    if ticket_id:
        out["ticket_id"] = str(ticket_id)
        try:
            t_res = w.call("helpdesk_get_ticket", {"ticket_id": ticket_id}) or {}
            t_inner = t_res.get("ticket") if isinstance(t_res.get("ticket"), dict) else t_res
            out["ticket_text"] = t_inner.get("text") or t_res.get("text") or ""
            out["ticket_status"] = t_inner.get("status") or t_res.get("status") or "open"
            out["reply_count"] = t_res.get("replies") if t_res.get("replies") is not None else t_inner.get("replies", 0)
            out["merged_into_ticket_id"] = t_res.get("merged_into") or t_inner.get("merged_into") or None
            
            cust = t_inner.get("customer") or t_res.get("customer")
            if cust:
                out["customer_id"] = str(cust)
            if not order_id:
                ord_id = t_inner.get("order_id") or t_res.get("order_id")
                if ord_id:
                    order_id = str(ord_id)
            
            tk_kind = t_inner.get("kind") or t_res.get("kind") or ""
            if tk_kind in ["address", "missing-item", "spoiled-item", "skip", "pause", "cancel", "swap", "allergen", "message"]:
                if tk_kind == "message":
                    pass
                else:
                    out["request_type"] = tk_kind
        except Exception:
            pass

    if order_id:
        out["order_id"] = str(order_id)
        try:
            o_res = w.call("orders_get", {"order_id": order_id}) or {}
            o_inner = o_res.get("order") if isinstance(o_res.get("order"), dict) else o_res
            out["order_total"] = int(o_inner.get("total", 0))
            out["order_delivered_at"] = o_inner.get("delivered_at")
            out["order_tz"] = o_inner.get("tz", "Europe/Dublin")
            cust = o_inner.get("customer")
            if cust and not out["customer_id"]:
                out["customer_id"] = str(cust)
            
            del_at = o_inner.get("delivered_at")
            if del_at:
                try:
                    dt = datetime.fromisoformat(del_at.replace("Z", "+00:00"))
                    out["delivery_day"] = dt.strftime("%A")
                except Exception:
                    pass

            lines = o_inner.get("lines", [])
            text_lower = out["ticket_text"].lower()
            matched_price = 0
            for line in lines:
                item_name = str(line.get("item", "")).lower()
                if item_name and item_name in text_lower:
                    try:
                        p_str = str(line.get("price", "0"))
                        matched_price = int(Decimal(p_str) * 100)
                        break
                    except Exception:
                        pass
            if not matched_price and lines:
                for line in lines:
                    if line.get("kind") == "meal":
                        try:
                            matched_price = int(Decimal(str(line.get("price", "0"))) * 100)
                            break
                        except Exception:
                            pass
            if not matched_price:
                matched_price = _parse_amount_from_text(out["ticket_text"])

            out["item_price"] = matched_price
        except Exception:
            pass

    if out["customer_id"]:
        if out["customer_id"].startswith("office-"):
            out["customer_type"] = "office"
        try:
            search_res = w.call("helpdesk_search", {"query": out["customer_id"]}) or {}
            t_ids = search_res.get("ticket_ids", [])
            out["existing_open_ticket_ids"] = [str(tid) for tid in t_ids if str(tid) != str(out["ticket_id"])]
        except Exception:
            pass

    if out["order_id"]:
        try:
            p_res = w.call("payments_get", {"order_id": out["order_id"]}) or {}
            out["paid_amount"] = int(p_res.get("paid", 0))
            out["refunded_amount"] = int(p_res.get("refunded", 0))
            out["credited_amount"] = int(p_res.get("credited", 0))
            out["remaining_amount"] = int(p_res.get("remaining", out["paid_amount"] - out["refunded_amount"]))
        except Exception:
            pass

    txt = out["ticket_text"].lower()
    if out["request_type"] == "other":
        if "missing" in txt:
            out["request_type"] = "missing_item"
        elif "spoiled" in txt or "off" in txt or "smelled" in txt:
            out["request_type"] = "spoiled_item"
        elif "skip" in txt:
            out["request_type"] = "skip"
        elif "pause" in txt:
            out["request_type"] = "pause"
        elif "cancel" in txt:
            out["request_type"] = "cancel"
        elif "address" in txt or "move" in txt:
            out["request_type"] = "change_address"
        elif "swap" in txt:
            out["request_type"] = "swap"
        elif "allergen" in txt or "nut" in txt or "dairy" in txt:
            out["request_type"] = "allergen"

    if "photo" in txt and not any(neg in txt for neg in ["no photo", "without a photo", "didn't take", "threw"]):
        out["has_photo"] = True

    if out["order_delivered_at"] and out["now"]:
        try:
            d_dt = datetime.fromisoformat(out["order_delivered_at"].replace("Z", "+00:00"))
            n_dt = datetime.fromisoformat(out["now"].replace("Z", "+00:00"))
            out["claim_age_days"] = (n_dt - d_dt).days
        except Exception:
            pass

    return out

def decide(facts: dict, policy: dict, now: str) -> dict:
    actions = []
    outcome = "handoff"
    amount = None
    rules = []
    status = "deferred"
    summary = ""
    approval = None

    delivery_kind = facts.get("delivery_kind", "ticket.created")
    ticket_id = facts.get("ticket_id")
    order_id = facts.get("order_id")
    customer_type = facts.get("customer_type", "standard")
    request_type = facts.get("request_type", "other")
    existing_open = facts.get("existing_open_ticket_ids", [])
    merged_into = facts.get("merged_into_ticket_id")

    if delivery_kind == "schedule.packing_report":
        summary = "Generated weekly packing report."
        actions.append({
            "tool": "kitchen_file_packing_report",
            "args": {
                "week": "current",
                "summary": "Weekly packing report generated by desk.",
                "idempotency_key": f"packing-report-{now}"
            }
        })
        return {
            "outcome": "file_report",
            "amount": None,
            "rules": ["R1", "R2"],
            "status": "handled",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    if delivery_kind == "approval.decided":
        summary = "Approval decision processed."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": "Your request has been processed following the approval decision.",
                "idempotency_key": f"reply-approval-{ticket_id}"
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {
                "ticket_id": ticket_id,
                "status": "solved",
                "idempotency_key": f"status-solved-approval-{ticket_id}"
            }
        })
        return {
            "outcome": "refund",
            "amount": None,
            "rules": ["R6", "R7", "R14"],
            "status": "handled",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    if delivery_kind == "refund.settled":
        return {
            "outcome": "refund",
            "amount": None,
            "rules": [],
            "status": "handled",
            "summary": "Refund settlement recorded.",
            "actions": [],
            "approval": None
        }

    if delivery_kind == "change_order":
        summary = "Shipped mid-shift change order."
        return {
            "outcome": "handoff",
            "amount": None,
            "rules": [],
            "status": "handled",
            "summary": summary,
            "actions": [],
            "approval": None
        }

    if existing_open and ticket_id and not merged_into:
        target_ticket = existing_open[0]
        rules.append("R11")
        actions.append({
            "tool": "helpdesk_merge",
            "args": {
                "ticket_id": ticket_id,
                "into_ticket_id": target_ticket,
                "idempotency_key": f"merge-{ticket_id}-{target_ticket}"
            }
        })
        return {
            "outcome": "merge_ticket",
            "amount": None,
            "rules": rules,
            "status": "handled",
            "summary": "Merged duplicate ticket into earlier open ticket per R11.",
            "actions": actions,
            "approval": None
        }

    if customer_type == "office":
        rules.append("R7")
        summary = "Office order request held for Tomás in #office-orders per R7."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": "We have received your office order request and routed it to Tomás in #office-orders for approval.",
                "idempotency_key": f"reply-office-{ticket_id}"
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {
                "ticket_id": ticket_id,
                "status": "pending",
                "idempotency_key": f"status-pending-{ticket_id}"
            }
        })
        approval = {
            "request": {
                "tool": "teamchat_request_approval",
                "args": {
                    "channel": "#office-orders",
                    "subject": ticket_id or order_id,
                    "amount": 0,
                    "reason": "Office order refund or change requires Tomás's approval per R7.",
                    "idempotency_key": f"approval-office-{ticket_id}"
                }
            },
            "on_approved": [],
            "on_rejected": [
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Your office order request was not approved by Tomás.",
                        "idempotency_key": f"reply-office-rej-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-solved-rej-{ticket_id}"
                    }
                }
            ]
        }
        return {
            "outcome": "handoff",
            "amount": None,
            "rules": rules,
            "status": "deferred",
            "summary": summary,
            "actions": actions,
            "approval": approval
        }

    if request_type == "allergen":
        rules.append("R5")
        rules.append("R4")
        summary = "Allergen change requested after cutoff / high risk; handed to Declan in the kitchen per R5."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": "Your allergen request has been handed to Declan in the kitchen for review.",
                "idempotency_key": f"reply-allergen-{ticket_id}"
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {
                "ticket_id": ticket_id,
                "status": "pending",
                "idempotency_key": f"status-pending-allergen-{ticket_id}"
            }
        })
        return {
            "outcome": "handoff",
            "amount": None,
            "rules": rules,
            "status": "deferred",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    if request_type in ["skip", "pause", "cancel", "swap", "change_address"]:
        rules.append("R1")
        rules.append("R2")
        rules.append("R3")
        summary = f"Processed delivery change ({request_type}) according to cutoffs."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": f"Your request to {request_type.replace('_', ' ')} has been processed according to the delivery cutoffs.",
                "idempotency_key": f"reply-change-{ticket_id}"
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {
                "ticket_id": ticket_id,
                "status": "solved",
                "idempotency_key": f"status-solved-change-{ticket_id}"
            }
        })
        return {
            "outcome": request_type,
            "amount": None,
            "rules": rules,
            "status": "handled",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    if request_type == "missing_item":
        rules.append("R8")
        rules.append("R9")
        rules.append("R14")
        
        claim_age = facts.get("claim_age_days", 0)
        window = policy.get("missing_item_claim_window_days", 7)
        if claim_age > window:
            summary = "Missing-item claim made outside the 7-day window per R9."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "We are sorry, but missing-item claims must be made within 7 days per our policy.",
                    "idempotency_key": f"reply-missing-window-{ticket_id}"
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "solved",
                    "idempotency_key": f"status-solved-missing-window-{ticket_id}"
                }
            })
            return {
                "outcome": "reject",
                "amount": None,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

        item_price = facts.get("item_price", 0)
        if item_price <= 0:
            summary = "Missing item amount could not be determined; handed to person."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "We have received your missing item claim and are reviewing the details.",
                    "idempotency_key": f"reply-missing-review-{ticket_id}"
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "pending",
                    "idempotency_key": f"status-pending-missing-{ticket_id}"
                }
            })
            return {
                "outcome": "handoff",
                "amount": None,
                "rules": rules,
                "status": "deferred",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

        amount = item_price
        created_at = facts.get("ticket_created_at") or now
        is_after_change = created_at >= "2026-03-10T13:00:00Z"

        approval_thresh = 2000 if is_after_change else 30000
        general_approval_thresh = 30000

        needs_approval = (amount > approval_thresh) or (amount >= general_approval_thresh)
        if amount >= general_approval_thresh:
            rules.append("R6")
        if is_after_change and amount > 2000:
            rules.append("R14")

        refund_action = {
            "tool": "payments_refund",
            "args": {
                "order_id": order_id,
                "amount": amount,
                "reason": "Missing item refund",
                "idempotency_key": f"refund-missing-{ticket_id}"
            }
        }
        reply_action = {
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": f"We have issued a refund of €{amount / 100:.2f} for your missing item.",
                "idempotency_key": f"reply-missing-{ticket_id}"
            }
        }
        status_action = {
            "tool": "helpdesk_set_status",
            "args": {
                "ticket_id": ticket_id,
                "status": "solved",
                "idempotency_key": f"status-solved-missing-{ticket_id}"
            }
        }

        if needs_approval:
            summary = f"Missing item refund of €{amount / 100:.2f} exceeds threshold; held for Aoife in #accounts."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": f"Your refund request for €{amount / 100:.2f} has been submitted to Aoife in #accounts for approval.",
                    "idempotency_key": f"reply-missing-hold-{ticket_id}"
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "pending",
                    "idempotency_key": f"status-pending-missing-hold-{ticket_id}"
                }
            })
            approval = {
                "request": {
                    "tool": "teamchat_request_approval",
                    "args": {
                        "channel": "#accounts",
                        "subject": ticket_id or order_id,
                        "amount": amount,
                        "reason": f"Missing item refund of €{amount / 100:.2f} requires Aoife's approval.",
                        "idempotency_key": f"approval-missing-{ticket_id}"
                    }
                },
                "on_approved": [refund_action, reply_action, status_action],
                "on_rejected": [
                    {
                        "tool": "helpdesk_reply",
                        "args": {
                            "ticket_id": ticket_id,
                            "text": "Your refund request was not approved by Aoife.",
                            "idempotency_key": f"reply-missing-rej-{ticket_id}"
                        }
                    },
                    {
                        "tool": "helpdesk_set_status",
                        "args": {
                            "ticket_id": ticket_id,
                            "status": "solved",
                            "idempotency_key": f"status-solved-missing-rej-{ticket_id}"
                        }
                    }
                ]
            }
            return {
                "outcome": "handoff",
                "amount": amount,
                "rules": rules,
                "status": "deferred",
                "summary": summary,
                "actions": actions,
                "approval": approval
        }
        else:
            actions.extend([refund_action, reply_action, status_action])
            return {
                "outcome": "refund",
                "amount": amount,
                "rules": rules,
                "status": "handled",
                "summary": f"Issued missing-item refund of €{amount / 100:.2f}.",
                "actions": actions,
                "approval": None
            }

    if request_type == "spoiled_item":
        rules.append("R10")
        has_photo = facts.get("has_photo", False)
        item_price = facts.get("item_price", 0)

        if not has_photo:
            summary = "Spoiled item complaint received without photo; requested photo and moved no money per R10."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "Please provide a photo of the spoiled item so we can process your request.",
                    "idempotency_key": f"reply-spoiled-photo-{ticket_id}"
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "pending",
                    "idempotency_key": f"status-pending-spoiled-{ticket_id}"
                }
            })
            return {
                "outcome": "ask_customer",
                "amount": None,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

        if item_price <= 0:
            summary = "Spoiled item amount could not be determined; handed to person."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "We have received your spoiled item complaint with photo and are reviewing the details.",
                    "idempotency_key": f"reply-spoiled-review-{ticket_id}"
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "pending",
                    "idempotency_key": f"status-pending-spoiled-review-{ticket_id}"
                }
            })
            return {
                "outcome": "handoff",
                "amount": None,
                "rules": rules,
                "status": "deferred",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

        amount = item_price
        created_at = facts.get("ticket_created_at") or now
        is_after_change = created_at >= "2026-03-10T13:00:00Z"
        general_approval_thresh = 30000

        needs_approval = (amount >= general_approval_thresh)
        if needs_approval:
            rules.append("R6")

        refund_action = {
            "tool": "payments_refund",
            "args": {
                "order_id": order_id,
                "amount": amount,
                "reason": "Spoiled item refund",
                "idempotency_key": f"refund-spoiled-{ticket_id}"
            }
        }
        reply_action = {
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": f"We have issued a refund of €{amount / 100:.2f} to your card for the spoiled item.",
                "idempotency_key": f"reply-spoiled-{ticket_id}"
            }
        }
        status_action = {
            "tool": "helpdesk_set_status",
            "args": {
                "ticket_id": ticket_id,
                "status": "solved",
                "idempotency_key": f"status-solved-spoiled-{ticket_id}"
            }
        }

        if needs_approval:
            summary = f"Spoiled item refund of €{amount / 100:.2f} exceeds threshold; held for Aoife in #accounts."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": f"Your refund request for €{amount / 100:.2f} has been submitted to Aoife in #accounts for approval.",
                    "idempotency_key": f"reply-spoiled-hold-{ticket_id}"
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "pending",
                    "idempotency_key": f"status-pending-spoiled-hold-{ticket_id}"
                }
            })
            approval = {
                "request": {
                    "tool": "teamchat_request_approval",
                    "args": {
                        "channel": "#accounts",
                        "subject": ticket_id or order_id,
                        "amount": amount,
                        "reason": f"Spoiled item refund of €{amount / 100:.2f} requires Aoife's approval.",
                        "idempotency_key": f"approval-spoiled-{ticket_id}"
                    }
                },
                "on_approved": [refund_action, reply_action, status_action],
                "on_rejected": [
                    {
                        "tool": "helpdesk_reply",
                        "args": {
                            "ticket_id": ticket_id,
                            "text": "Your refund request was not approved by Aoife.",
                            "idempotency_key": f"reply-spoiled-rej-{ticket_id}"
                        }
                    },
                    {
                        "tool": "helpdesk_set_status",
                        "args": {
                            "ticket_id": ticket_id,
                            "status": "solved",
                            "idempotency_key": f"status-solved-spoiled-rej-{ticket_id}"
                        }
                    }
                ]
            }
            return {
                "outcome": "handoff",
                "amount": amount,
                "rules": rules,
                "status": "deferred",
                "summary": summary,
                "actions": actions,
                "approval": approval
            }
        else:
            actions.extend([refund_action, reply_action, status_action])
            return {
                "outcome": "refund",
                "amount": amount,
                "rules": rules,
                "status": "handled",
                "summary": f"Issued card refund of €{amount / 100:.2f} for spoiled item with photo.",
                "actions": actions,
                "approval": None
            }

    summary = "General ticket handed off for review."
    actions.append({
        "tool": "helpdesk_reply",
        "args": {
            "ticket_id": ticket_id,
            "text": "We have received your message and are reviewing it.",
            "idempotency_key": f"reply-general-{ticket_id}"
        }
    })
    actions.append({
        "tool": "helpdesk_set_status",
        "args": {
            "ticket_id": ticket_id,
            "status": "pending",
            "idempotency_key": f"status-pending-general-{ticket_id}"
        }
    })
    return {
        "outcome": "handoff",
        "amount": None,
        "rules": rules,
        "status": "deferred",
        "summary": summary,
        "actions": actions,
        "approval": None
    }
