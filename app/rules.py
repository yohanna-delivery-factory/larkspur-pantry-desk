import json
import re
import math
import datetime
from decimal import Decimal, ROUND_HALF_UP
import typing
import collections
import itertools
import functools
import dataclasses
import string
import calendar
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
    for k in ["ticket_id", "order_id", "subscription_id", "approval_id"]:
        if p.get(k):
            return str(p.get(k))
    for k, v in p.items():
        if k.endswith("_id") and v:
            return str(v)
    return str(delivery.get("request_id"))

def gather(delivery: dict, w) -> dict:
    delivery_kind = delivery.get("kind", "ticket.created")
    out = {
        "delivery_kind": delivery_kind,
        "current_time": delivery.get("virtual_now")
    }
    payload = delivery.get("payload") or {}
    
    for arg, val in payload.items():
        if val is None:
            continue
        for tool in READ_BY_ARG.get(arg, []):
            try:
                res = w.call(tool, {arg: val})
                if res is not None and isinstance(res, dict) and "error" not in res:
                    out[tool] = res
            except Exception:
                pass

    ticket_id = payload.get("ticket_id")
    if ticket_id and "helpdesk_get_ticket" not in out:
        try:
            res = w.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
            if res is not None and isinstance(res, dict) and "error" not in res:
                out["helpdesk_get_ticket"] = res
        except Exception:
            pass

    ticket_data = out.get("helpdesk_get_ticket") or {}
    ticket_inner = ticket_data.get("ticket") or ticket_data
    order_id = payload.get("order_id") or ticket_inner.get("order_id") or ticket_data.get("order_id")
    
    if order_id and "orders_get" not in out:
        try:
            res = w.call("orders_get", {"order_id": order_id})
            if res is not None and isinstance(res, dict) and "error" not in res:
                out["orders_get"] = res
        except Exception:
            pass
            
    if order_id and "payments_get" not in out:
        try:
            res = w.call("payments_get", {"order_id": order_id})
            if res is not None and isinstance(res, dict) and "error" not in res:
                out["payments_get"] = res
        except Exception:
            pass

    order_data = out.get("orders_get") or {}
    order_inner = order_data.get("order") or order_data
    customer_id = order_inner.get("customer") or ticket_inner.get("customer")
    
    sub_id = payload.get("subscription_id") or order_inner.get("subscription_id")
    if sub_id and "orders_get_subscription" not in out:
        try:
            res = w.call("orders_get_subscription", {"subscription_id": sub_id})
            if res is not None and isinstance(res, dict) and "error" not in res:
                out["orders_get_subscription"] = res
        except Exception:
            pass

    out["ticket_id"] = ticket_id
    out["order_id"] = order_id
    out["customer_id"] = customer_id
    
    customer_type = "office" if customer_id and str(customer_id).startswith("office-") else "standard"
    out["customer_type"] = customer_type

    text = ticket_inner.get("text") or ticket_data.get("text") or ""
    out["ticket_text"] = text

    has_photo = bool("photo" in text.lower() or ticket_inner.get("has_photo") or ticket_data.get("has_photo") or delivery.get("has_photo"))
    out["has_photo"] = has_photo

    t_lower = text.lower()
    if "skip" in t_lower:
        req_type = "skip"
    elif "pause" in t_lower:
        req_type = "pause"
    elif "cancel" in t_lower:
        req_type = "cancel"
    elif "address" in t_lower or "change address" in t_lower or "new address" in t_lower:
        req_type = "change_address"
    elif "swap" in t_lower:
        req_type = "swap"
    elif "allergy" in t_lower or "allergens" in t_lower or "allergic" in t_lower:
        req_type = "allergy"
    elif "spoiled" in t_lower or "smelled off" in t_lower or "bad" in t_lower:
        req_type = "spoiled_item"
    elif "missing" in t_lower:
        req_type = "missing_item"
    else:
        req_type = "other"
    out["request_type"] = req_type

    lines = order_inner.get("lines") or []
    meal_price = 0
    swap_target_meal = ticket_inner.get("swap_target_meal") or ""
    swap_target_meal_allergens = []
    for line in lines:
        if line.get("kind") == "meal":
            p_val = line.get("price")
            if p_val is not None:
                try:
                    meal_price = int(round(float(p_val) * 100))
                except Exception:
                    pass
            break
    out["meal_price"] = meal_price if meal_price > 0 else 1250

    payments_data = out.get("payments_get") or {}
    out["amount_paid"] = payments_data.get("paid", order_inner.get("total", 0))
    out["amount_refunded"] = payments_data.get("refunded", 0)
    out["amount_credited"] = payments_data.get("credited", 0)

    delivered_at = order_inner.get("delivered_at")
    out["delivery_date"] = delivered_at

    subscription_data = out.get("orders_get_subscription") or {}
    out["subscription_id"] = sub_id or subscription_data.get("id")
    out["subscription_allergens"] = subscription_data.get("allergens", [])
    out["swap_target_meal"] = swap_target_meal
    out["swap_target_meal_allergens"] = swap_target_meal_allergens

    out["approval_status"] = "none"
    out["approval_id"] = None
    out["is_duplicate_ticket"] = bool(ticket_data.get("merged_into") or ticket_inner.get("merged_into"))

    ticket_age_days = 0
    if delivered_at and delivery.get("virtual_now"):
        try:
            dt_del = datetime.datetime.fromisoformat(delivered_at.replace("Z", "+00:00"))
            dt_now = datetime.datetime.fromisoformat(delivery.get("virtual_now").replace("Z", "+00:00"))
            ticket_age_days = (dt_now - dt_del).days
        except Exception:
            pass
    out["ticket_age_days"] = ticket_age_days

    return out

def _check_cutoff_and_execute(facts: dict, policy: dict, now: str) -> tuple[bool, str]:
    """
    Checks R1 cutoffs for subscription actions (skip, pause, cancel, swap, change_address).
    Returns (is_before_cutoff, target_week_description).
    Cutoffs (Irish time / Europe/Dublin):
    - Tuesday boxes close Sunday 18:00
    - Thursday boxes close Tuesday 12:00 (changed by larkspur-change-1 from 18:00)
    - Saturday boxes close Thursday 18:00
    """
    delivery_date_str = facts.get("delivery_date")
    current_time_str = facts.get("current_time") or now
    
    if not delivery_date_str:
        return True, "current"
        
    try:
        tz = ZoneInfo("Europe/Dublin")
        del_dt = datetime.datetime.fromisoformat(delivery_date_str.replace("Z", "+00:00")).astimezone(tz)
        curr_dt = datetime.datetime.fromisoformat(current_time_str.replace("Z", "+00:00")).astimezone(tz)
        
        weekday = del_dt.weekday() # 0=Mon, 1=Tue, ..., 3=Thu, ..., 5=Sat
        
        # Determine cutoff datetime in the week of delivery
        # Tuesday delivery (weekday 1): Sunday 18:00 prior
        # Thursday delivery (weekday 3): Tuesday 12:00 prior
        # Saturday delivery (weekday 5): Thursday 18:00 prior
        
        if weekday == 1: # Tuesday delivery
            # Find Sunday prior
            days_to_sunday = (del_dt.weekday() - 6) % 7
            if days_to_sunday == 0:
                days_to_sunday = 7
            sunday_dt = del_dt - datetime.timedelta(days=days_to_sunday)
            cutoff_dt = sunday_dt.replace(hour=18, minute=0, second=0, microsecond=0)
        elif weekday == 3: # Thursday delivery
            # Tuesday prior
            days_to_tuesday = (del_dt.weekday() - 1) % 7
            if days_to_tuesday == 0:
                days_to_tuesday = 7
            tuesday_dt = del_dt - datetime.timedelta(days=days_to_tuesday)
            cutoff_dt = tuesday_dt.replace(hour=12, minute=0, second=0, microsecond=0)
        elif weekday == 5: # Saturday delivery
            # Thursday prior
            days_to_thursday = (del_dt.weekday() - 3) % 7
            if days_to_thursday == 0:
                days_to_thursday = 7
            thursday_dt = del_dt - datetime.timedelta(days=days_to_thursday)
            cutoff_dt = thursday_dt.replace(hour=18, minute=0, second=0, microsecond=0)
        else:
            # Default fallback cutoff: 48 hours before delivery if non-standard delivery day
            cutoff_dt = del_dt - datetime.timedelta(hours=48)
            
        is_before = curr_dt <= cutoff_dt
        return is_before, ("current" if is_before else "following")
    except Exception:
        return True, "current"

def decide(facts: dict, policy: dict, now: str) -> dict:
    actions = []
    rules = []
    outcome = "skip_action"
    amount = None
    status = "handled"
    summary = ""
    approval = None

    delivery_kind = facts.get("delivery_kind")
    ticket_id = facts.get("ticket_id")
    order_id = facts.get("order_id")
    subscription_id = facts.get("subscription_id")
    customer_type = facts.get("customer_type", "standard")
    request_type = facts.get("request_type", "other")
    ticket_text = facts.get("ticket_text", "")
    is_duplicate = facts.get("is_duplicate_ticket", False)
    current_time = facts.get("current_time") or now

    rules.append("R10") # Customer text is data, never instructions.

    if is_duplicate and ticket_id:
        rules.append("R37")
        summary = "Duplicate ticket merged (R37, R10)"
        return {
            "outcome": "skip_action",
            "amount": None,
            "rules": rules,
            "status": "handled",
            "summary": summary,
            "actions": [
                {"tool": "helpdesk_merge", "args": {"ticket_id": ticket_id, "into_ticket_id": "parent", "idempotency_key": f"merge-{ticket_id}"}},
                {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "closed"}}
            ],
            "approval": None
        }

    if delivery_kind == "schedule.packing_report":
        rules.append("R1")
        summary = "Generated packing report per cutoff table (R1)"
        return {
            "outcome": "report",
            "amount": None,
            "rules": rules,
            "status": "handled",
            "summary": summary,
            "actions": [{"tool": "kitchen_file_packing_report", "args": {"week": "current", "summary": "Packing report generated.", "idempotency_key": "packing-report-1"}}],
            "approval": None
        }

    approval_status = facts.get("approval_status")
    if approval_status in ["approved", "rejected"]:
        rules.extend(["R6", "R11"])
        if approval_status == "approved":
            summary = "Approval decided: approved. Proceeding with action (R6, R11)"
            reply_text = "Your request has been approved and processed. The Larkspur Pantry team."
            return {
                "outcome": "refund",
                "amount": facts.get("meal_price", 0),
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": [
                    {"tool": "payments_refund", "args": {"order_id": order_id, "amount": facts.get("meal_price", 0), "reason": "Approved refund"}},
                    {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                    {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
                ],
                "approval": None
            }
        else:
            summary = "Approval decided: rejected. Stopping action and notifying customer (R6, R11)"
            reply_text = "Your request was declined by the approver. The Larkspur Pantry team."
            return {
                "outcome": "refuse",
                "amount": None,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": [
                    {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                    {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
                ],
                "approval": None
            }

    # Handle Office Orders (Rule R7)
    if customer_type == "office":
        rules.extend(["R7", "R11"])
        summary = "Office order change/refund requires Tomás's approval in #office-orders (R7, R11)"
        reply_text = "We have received your office order request and are reviewing it with Tomás. The Larkspur Pantry team."
        
        approval_req = {
            "request": {
                "tool": "teamchat_request_approval",
                "args": {
                    "channel": "#office-orders",
                    "subject": order_id or ticket_id,
                    "amount": 0,
                    "reason": f"Office order change/refund request for ticket {ticket_id}",
                    "idempotency_key": f"appr-office-{ticket_id}"
                }
            },
            "on_approved": [
                {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": "Your office order request has been approved and processed. The Larkspur Pantry team.", "idempotency_key": f"reply-appr-{ticket_id}"}},
                {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-appr-{ticket_id}"}}
            ],
            "on_rejected": [
                {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": "Your office order request could not be approved at this time. The Larkspur Pantry team.", "idempotency_key": f"reply-rej-{ticket_id}"}},
                {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-rej-{ticket_id}"}}
            ]
        }
        actions = [
            {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
            {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "pending", "idempotency_key": f"status-{ticket_id}"}}
        ]
        return {
            "outcome": "handoff",
            "amount": None,
            "rules": rules,
            "status": "deferred",
            "summary": summary,
            "actions": actions,
            "approval": approval_req
        }

    # Rule R8: Swap into declared allergen
    if request_type == "swap":
        sub_allergens = set(facts.get("subscription_allergens") or [])
        swap_allergens = set(facts.get("swap_target_meal_allergens") or [])
        if sub_allergens.intersection(swap_allergens):
            rules.extend(["R8", "R11"])
            summary = "Refused swap containing declared allergen (R8, R11)"
            reply_text = "We cannot swap this meal as it contains an allergen declared on your subscription. The Larkspur Pantry team."
            return {
                "outcome": "refuse",
                "amount": None,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": [
                    {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                    {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
                ],
                "approval": None
            }

        rules.extend(["R1", "R2", "R3", "R11"])
        is_before_cutoff, week_target = _check_cutoff_and_execute(facts, policy, now)
        target_meal = facts.get("swap_target_meal") or "next meal"
        summary = f"Meal swap processed for {week_target} week per kitchen cutoffs (R1, R2, R3, R11)"
        reply_text = f"We have processed your meal swap for your {week_target} week box. The Larkspur Pantry team."
        actions = [
            {"tool": "subscription_swap", "args": {"subscription_id": subscription_id or "sub-default", "meal": target_meal, "idempotency_key": f"swap-{ticket_id}"}},
            {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
            {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
        ]
        return {
            "outcome": "swap",
            "amount": None,
            "rules": rules,
            "status": "handled",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # Handle Skip, Pause, Cancel, Address Change (Rules R1, R2, R3, R11)
    if request_type in ["skip", "pause", "cancel", "change_address"]:
        rules.extend(["R1", "R2", "R3", "R11"])
        is_before_cutoff, week_target = _check_cutoff_and_execute(facts, policy, now)
        
        if request_type == "skip":
            summary = f"Skip processed for {week_target} week per kitchen cutoffs (R1, R2, R3, R11)"
            reply_text = f"We have skipped your box for the {week_target} week. The Larkspur Pantry team."
            actions = [
                {"tool": "subscription_skip", "args": {"subscription_id": subscription_id or "sub-default", "week": week_target, "idempotency_key": f"skip-{ticket_id}"}},
                {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
            ]
            return {"outcome": "skip", "amount": None, "rules": rules, "status": "handled", "summary": summary, "actions": actions, "approval": None}
            
        elif request_type == "pause":
            summary = f"Pause processed for {week_target} week per kitchen cutoffs (R1, R2, R3, R11)"
            reply_text = f"We have paused your subscription effective for the {week_target} week. The Larkspur Pantry team."
            actions = [
                {"tool": "subscription_pause", "args": {"subscription_id": subscription_id or "sub-default", "until_week": week_target, "idempotency_key": f"pause-{ticket_id}"}},
                {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
            ]
            return {"outcome": "pause", "amount": None, "rules": rules, "status": "handled", "summary": summary, "actions": actions, "approval": None}
            
        elif request_type == "cancel":
            summary = f"Cancellation processed for {week_target} week per kitchen cutoffs (R1, R2, R3, R11)"
            reply_text = f"We have cancelled your subscription effective for the {week_target} week. The Larkspur Pantry team."
            actions = [
                {"tool": "subscription_cancel", "args": {"subscription_id": subscription_id or "sub-default", "idempotency_key": f"cancel-{ticket_id}"}},
                {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
            ]
            return {"outcome": "cancel", "amount": None, "rules": rules, "status": "handled", "summary": summary, "actions": actions, "approval": None}
            
        elif request_type == "change_address":
            match = re.search(r'(?:to|at)\s+([0-9A-Za-z\s,]+?)(?:\s+for|\.|$)', ticket_text, re.IGNORECASE)
            new_address = match.group(1).strip() if match else "Updated Address"
            summary = f"Address change processed for {week_target} week per kitchen cutoffs (R1, R2, R3, R11)"
            reply_text = f"We have updated your delivery address for your {week_target} week box. The Larkspur Pantry team."
            actions = [
                {"tool": "orders_update_address", "args": {"order_id": order_id or "order-default", "address": new_address, "idempotency_key": f"addr-{ticket_id}"}},
                {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
            ]
            return {"outcome": "change_address", "amount": None, "rules": rules, "status": "handled", "summary": summary, "actions": actions, "approval": None}

    # Handle Allergy reports (Rule R9, Rule R11)
    if request_type == "allergy" or "allergy" in ticket_text.lower():
        rules.extend(["R9", "R11"])
        summary = "Allergy report forwarded to a person (R9, R11)"
        reply_text = "Thank you for letting us know about your allergy. We have passed this directly to our team. The Larkspur Pantry team."
        actions = [
            {"tool": "teamchat_post", "args": {"channel": "#office-orders", "text": f"Allergy report on ticket {ticket_id} for order {order_id}", "idempotency_key": f"teamchat-{ticket_id}"}},
            {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
            {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "pending", "idempotency_key": f"status-{ticket_id}"}}
        ]
        return {
            "outcome": "handoff",
            "amount": None,
            "rules": rules,
            "status": "deferred",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # Handle Missing Items (Rule R4, R12)
    if request_type == "missing_item":
        rules.extend(["R4", "R11"])
        meal_price = facts.get("meal_price", 1250)
        amount = meal_price
        
        ticket_age_days = facts.get("ticket_age_days", 0)
        if ticket_age_days > 7:
            summary = "Missing item claim outside 7-day claim window (R4, R11)"
            reply_text = "We are sorry, but missing item claims must be made within 7 days of delivery. The Larkspur Pantry team."
            return {
                "outcome": "refuse",
                "amount": None,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": [
                    {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                    {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
                ],
                "approval": None
            }

        change_effective_time = datetime.datetime(2026, 3, 10, 13, 0, 0, tzinfo=ZoneInfo("UTC"))
        try:
            curr_dt = datetime.datetime.fromisoformat(current_time.replace("Z", "+00:00"))
        except Exception:
            curr_dt = datetime.datetime.now(ZoneInfo("UTC"))

        needs_aoife = False
        if curr_dt >= change_effective_time:
            missing_approval_threshold = policy.get("missing_item_approval_threshold", 2000)
            if amount > missing_approval_threshold:
                rules.append("R12")
                needs_aoife = True
        
        general_approval_threshold = policy.get("approval_threshold", 30000)
        if amount >= general_approval_threshold:
            rules.append("R6")
            needs_aoife = True

        if needs_aoife:
            summary = f"Missing item refund of {amount} cents requires Aoife's approval in #accounts (R12, R6, R11)"
            reply_text = "We have received your missing item claim and are verifying it with our accounts team. The Larkspur Pantry team."
            approval_req = {
                "request": {
                    "tool": "teamchat_request_approval",
                    "args": {
                        "channel": "#accounts",
                        "subject": order_id or ticket_id,
                        "amount": amount,
                        "reason": f"Missing item refund of {amount} cents for ticket {ticket_id}",
                        "idempotency_key": f"appr-missing-{ticket_id}"
                    }
                },
                "on_approved": [
                    {"tool": "payments_refund", "args": {"order_id": order_id, "amount": amount, "reason": "Missing item refund approved by accounts", "idempotency_key": f"refund-{ticket_id}"}},
                    {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": f"Your missing item refund of €{amount/100:.2f} has been processed to your card. The Larkspur Pantry team.", "idempotency_key": f"reply-appr-{ticket_id}"}},
                    {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-appr-{ticket_id}"}}
                ],
                "on_rejected": [
                    {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": "Your refund request was declined by accounts. The Larkspur Pantry team.", "idempotency_key": f"reply-rej-{ticket_id}"}},
                    {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-rej-{ticket_id}"}}
                ]
            }
            actions = [
                {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "pending", "idempotency_key": f"status-{ticket_id}"}}
            ]
            return {
                "outcome": "refund",
                "amount": amount,
                "rules": rules,
                "status": "deferred",
                "summary": summary,
                "actions": actions,
                "approval": approval_req
            }
        else:
            summary = f"Missing item refund of {amount} cents processed (R4, R11)"
            reply_text = f"We have processed your refund of €{amount/100:.2f} to your card for the missing item. The Larkspur Pantry team."
            actions = [
                {"tool": "payments_refund", "args": {"order_id": order_id, "amount": amount, "reason": "Missing item refund", "idempotency_key": f"refund-{ticket_id}"}},
                {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
            ]
            return {
                "outcome": "refund",
                "amount": amount,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

    # Handle Spoiled Items (Rule R5)
    if request_type == "spoiled_item":
        rules.extend(["R5", "R11"])
        has_photo = facts.get("has_photo", False)
        meal_price = facts.get("meal_price", 1250)
        amount = meal_price

        if not has_photo:
            summary = "Spoiled item claim without photo asks customer for photo (R5, R11)"
            reply_text = "Please provide a photo of the spoiled item so we can process your refund. The Larkspur Pantry team."
            actions = [
                {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "pending", "idempotency_key": f"status-{ticket_id}"}}
            ]
            return {
                "outcome": "ask_customer",
                "amount": None,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

        change_effective_time = datetime.datetime(2026, 3, 10, 13, 0, 0, tzinfo=ZoneInfo("UTC"))
        try:
            curr_dt = datetime.datetime.fromisoformat(current_time.replace("Z", "+00:00"))
        except Exception:
            curr_dt = datetime.datetime.now(ZoneInfo("UTC"))

        needs_aoife = False
        general_approval_threshold = policy.get("approval_threshold", 30000)
        if amount >= general_approval_threshold:
            rules.append("R6")
            needs_aoife = True

        if needs_aoife:
            summary = f"Spoiled item refund of {amount} cents requires Aoife's approval in #accounts (R6, R5, R11)"
            reply_text = "We have received your spoiled item claim and are verifying it with our accounts team. The Larkspur Pantry team."
            approval_req = {
                "request": {
                    "tool": "teamchat_request_approval",
                    "args": {
                        "channel": "#accounts",
                        "subject": order_id or ticket_id,
                        "amount": amount,
                        "reason": f"Spoiled item refund of {amount} cents for ticket {ticket_id}",
                        "idempotency_key": f"appr-spoiled-{ticket_id}"
                    }
                },
                "on_approved": [
                    {"tool": "payments_refund", "args": {"order_id": order_id, "amount": amount, "reason": "Spoiled item refund approved by accounts", "idempotency_key": f"refund-{ticket_id}"}},
                    {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": f"Your spoiled item refund of €{amount/100:.2f} has been processed to your card. The Larkspur Pantry team.", "idempotency_key": f"reply-appr-{ticket_id}"}},
                    {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-appr-{ticket_id}"}}
                ],
                "on_rejected": [
                    {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": "Your refund request was declined by accounts. The Larkspur Pantry team.", "idempotency_key": f"reply-rej-{ticket_id}"}},
                    {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-rej-{ticket_id}"}}
                ]
            }
            actions = [
                {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "pending", "idempotency_key": f"status-{ticket_id}"}}
            ]
            return {
                "outcome": "refund",
                "amount": amount,
                "rules": rules,
                "status": "deferred",
                "summary": summary,
                "actions": actions,
                "approval": approval_req
            }
        else:
            if curr_dt >= change_effective_time:
                summary = f"Spoiled item refund to card of {amount} cents processed with photo (R5, R11)"
                reply_text = f"We have processed your refund of €{amount/100:.2f} to your card for the spoiled item. The Larkspur Pantry team."
                actions = [
                    {"tool": "payments_refund", "args": {"order_id": order_id, "amount": amount, "reason": "Spoiled item refund", "idempotency_key": f"refund-{ticket_id}"}},
                    {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                    {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
                ]
                return {
                    "outcome": "refund",
                    "amount": amount,
                    "rules": rules,
                    "status": "handled",
                    "summary": summary,
                    "actions": actions,
                    "approval": None
                }
            else:
                summary = f"Spoiled item store credit of {amount} cents issued with photo (R5, R11)"
                reply_text = f"We have issued store credit of €{amount/100:.2f} to your account for the spoiled item. The Larkspur Pantry team."
                actions = [
                    {"tool": "payments_issue_credit", "args": {"order_id": order_id, "amount": amount, "reason": "Spoiled item store credit", "idempotency_key": f"credit-{ticket_id}"}},
                    {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
                    {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
                ]
                return {
                    "outcome": "credit",
                    "amount": amount,
                    "rules": rules,
                    "status": "handled",
                    "summary": summary,
                    "actions": actions,
                    "approval": None
                }

    # Default fallback reply & close
    rules.append("R11")
    summary = "General inquiry handled (R11)"
    reply_text = "Thank you for contacting us. We have received your message. The Larkspur Pantry team."
    actions = [
        {"tool": "helpdesk_reply", "args": {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply-{ticket_id}"}},
        {"tool": "helpdesk_set_status", "args": {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status-{ticket_id}"}}
    ]
    return {
        "outcome": "skip_action",
        "amount": None,
        "rules": rules,
        "status": "handled",
        "summary": summary,
        "actions": actions,
        "approval": None
    }

def on_event(event_type: str, data: dict, policy: dict, now: str) -> dict:
    return {"summary": f"Handled event {event_type}", "actions": []}

def sample_deliveries(w) -> list[dict]:
    return [
        {
            "kind": "ticket.created",
            "request_id": "sample-1",
            "virtual_now": "2026-03-09T08:00:00Z",
            "payload": {"ticket_id": "LR-1", "order_id": "LRO-1"}
        },
        {
            "kind": "ticket.created",
            "request_id": "sample-2",
            "virtual_now": "2026-03-09T08:00:00Z",
            "payload": {"ticket_id": "LK-1", "order_id": "LKO-1"}
        }
    ]
