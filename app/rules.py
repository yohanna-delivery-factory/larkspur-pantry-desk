from datetime import datetime, timedelta, time
from decimal import Decimal, ROUND_HALF_UP
import re
from zoneinfo import ZoneInfo

ALLOWED_IMPORTS = ["json", "re", "math", "datetime", "decimal", "typing", "collections", "itertools", "functools", "dataclasses", "string", "calendar", "zoneinfo"]

IRISH_TZ = ZoneInfo("Europe/Dublin")

def subject(delivery: dict) -> str:
    """
    Returns a stable ID for the piece of work (R12, events).
    """
    payload = delivery.get("payload", {})
    if delivery.get("kind") == "ticket.created":
        return payload.get("ticket_id", "unknown-ticket")
    elif delivery.get("kind") == "schedule.packing_report":
        return f"packing-report-{payload.get('week', 'current')}"
    elif delivery.get("kind") in ("approval.decided", "refund.settled"):
        return payload.get("approval_id") or payload.get("refund_id") or payload.get("ticket_id", "unknown-event")
    elif delivery.get("kind") == "change_order":
        return payload.get("order_id", "unknown-order")
    return payload.get("ticket_id") or payload.get("order_id") or "unknown-subject"

def parse_irish_datetime(dt_str: str) -> datetime:
    """Parses an ISO datetime string and converts/interprets it in Irish time."""
    if not dt_str:
        return datetime.now(IRISH_TZ)
    try:
        dt = datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=IRISH_TZ)
        return dt.astimezone(IRISH_TZ)
    except Exception:
        return datetime.now(IRISH_TZ)

def get_delivery_day_and_cutoff(delivery_day: str, delivered_at_dt: datetime) -> tuple[str, datetime]:
    """
    Determines delivery day of week and its packing cutoff in Irish time (R4).
    Tuesday boxes close Sunday 18:00
    Thursday boxes close Tuesday 18:00
    Saturday boxes close Thursday 18:00
    """
    day = (delivery_day or "").lower().strip()
    d_map = {"tuesday": 1, "thursday": 3, "saturday": 5, "tue": 1, "thu": 3, "sat": 5}
    target_weekday = d_map.get(day, 1)
    
    days_to_mon = delivered_at_dt.weekday()
    monday = delivered_at_dt.date() - timedelta(days=days_to_mon)
    
    if target_weekday == 1:
        sun_date = monday - timedelta(days=1)
        cutoff = datetime.combine(sun_date, time(18, 0), tzinfo=IRISH_TZ)
        return "tuesday", cutoff
    elif target_weekday == 3:
        tue_date = monday + timedelta(days=1)
        cutoff = datetime.combine(tue_date, time(18, 0), tzinfo=IRISH_TZ)
        return "thursday", cutoff
    elif target_weekday == 5:
        thu_date = monday + timedelta(days=3)
        cutoff = datetime.combine(thu_date, time(18, 0), tzinfo=IRISH_TZ)
        return "saturday", cutoff
    else:
        sun_date = monday - timedelta(days=1)
        cutoff = datetime.combine(sun_date, time(18, 0), tzinfo=IRISH_TZ)
        return "tuesday", cutoff

def gather(delivery: dict, w) -> dict:
    """
    Reads the world and returns the FACTS dict (R1). Customer text is treated strictly as data.
    """
    kind = delivery.get("kind")
    payload = delivery.get("payload", {})
    ticket_id = payload.get("ticket_id")
    order_id = payload.get("order_id")
    
    ticket_text = ""
    customer_id = ""
    subscription_id = ""
    ticket_status = "open"
    request_type = "unknown"
    repeat_ticket_exists = False
    first_ticket_id = None
    order_delivered_at = None
    delivery_day_of_week = "tuesday"
    item_price = 0
    has_photo = False
    declared_allergens = ""
    swap_meal_allergens = ""
    available_swap_has_allergen = False
    team_confirmed = True
    days_since_delivery = 0
    approval_id = payload.get("approval_id")
    approval_status = payload.get("status", "none")
    refund_amount = 0
    credit_amount = 0
    packing_report_week = payload.get("week", "current")

    if ticket_id:
        try:
            t_res = w.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
            if isinstance(t_res, dict):
                ticket_text = t_res.get("text", "") or t_res.get("message", "")
                ticket_status = t_res.get("status", "open")
                order_id = order_id or t_res.get("order_id")
                customer_id = t_res.get("customer_id", "")
                
                # Check inner ticket dict if present
                inner_t = t_res.get("ticket")
                if isinstance(inner_t, dict):
                    ticket_text = ticket_text or inner_t.get("text", "")
                    ticket_status = inner_t.get("status", ticket_status)
                    order_id = order_id or inner_t.get("order_id")
                    customer_id = customer_id or inner_t.get("customer", "")
        except Exception:
            pass

    if order_id:
        try:
            o_res = w.call("orders_get", {"order_id": order_id})
            if isinstance(o_res, dict):
                order_dict = o_res.get("order", o_res)
                if isinstance(order_dict, dict):
                    customer_id = customer_id or order_dict.get("customer", "")
                    order_delivered_at = order_dict.get("delivered_at")
                    subscription_id = order_dict.get("subscription_id", "")
        except Exception:
            pass

    if customer_id and ticket_id:
        try:
            s_res = w.call("helpdesk_search", {"query": customer_id})
            if isinstance(s_res, dict) and "ticket_ids" in s_res:
                t_ids = s_res["ticket_ids"]
                if len(t_ids) > 1:
                    t_ids_sorted = sorted(t_ids)
                    if t_ids_sorted[0] != ticket_id:
                        repeat_ticket_exists = True
                        first_ticket_id = t_ids_sorted[0]
        except Exception:
            pass

    if subscription_id:
        try:
            sub_res = w.call("orders_get_subscription", {"subscription_id": subscription_id})
            if isinstance(sub_res, dict):
                declared_allergens = ",".join(sub_res.get("allergens", []))
                delivery_day_of_week = sub_res.get("delivery_day", "tuesday")
        except Exception:
            pass

    lower_text = ticket_text.lower()
    
    # R2 / R3 / R7 / R8 / R13 request classification
    if "skip" in lower_text:
        request_type = "skip"
    elif "pause" in lower_text:
        request_type = "pause"
    elif "cancel" in lower_text:
        request_type = "cancel"
    elif "address" in lower_text or "move" in lower_text:
        request_type = "change_address"
    elif "swap" in lower_text or "exchange" in lower_text:
        request_type = "swap_meal"
        if "peanut" in lower_text or "nut" in lower_text:
            swap_meal_allergens = "peanut"
            available_swap_has_allergen = True
    elif "missing" in lower_text or "forgot" in lower_text or "didn't get" in lower_text:
        request_type = "missing_item"
    elif "spoiled" in lower_text or "damaged" in lower_text or "rotten" in lower_text or "bad" in lower_text:
        request_type = "spoiled_item"
    else:
        request_type = "unknown"
        team_confirmed = False

    if "photo" in lower_text or "picture" in lower_text or "attached" in lower_text or "image" in lower_text:
        has_photo = True

    if order_id:
        try:
            p_res = w.call("payments_get", {"order_id": order_id})
            if isinstance(p_res, dict):
                remaining = p_res.get("remaining", 0)
                item_price = remaining if remaining > 0 else 1500
            else:
                item_price = 1500
        except Exception:
            item_price = 1500
    else:
        item_price = 1500

    if request_type == "missing_item":
        refund_amount = item_price
    elif request_type == "spoiled_item":
        credit_amount = item_price

    if kind in ("approval.decided", "refund.settled"):
        refund_amount = payload.get("amount", item_price)

    now_str = delivery.get("virtual_now", datetime.now(IRISH_TZ).isoformat())
    now_dt = parse_irish_datetime(now_str)
    delivered_dt = parse_irish_datetime(order_delivered_at)
    box_day, cutoff_dt = get_delivery_day_and_cutoff(delivery_day_of_week, delivered_dt)
    is_before_cutoff = now_dt < cutoff_dt

    days_since_delivery = (now_dt.date() - delivered_dt.date()).days if order_delivered_at else 0

    facts = {
        "delivery_kind": kind,
        "ticket_id": ticket_id,
        "order_id": order_id,
        "customer_id": customer_id,
        "subscription_id": subscription_id,
        "ticket_status": ticket_status,
        "ticket_text": ticket_text,
        "request_type": request_type,
        "repeat_ticket_exists": repeat_ticket_exists,
        "first_ticket_id": first_ticket_id,
        "order_delivered_at": order_delivered_at,
        "delivery_day_of_week": box_day,
        "now": now_str,
        "is_before_cutoff": is_before_cutoff,
        "item_price": item_price,
        "has_photo": has_photo,
        "declared_allergens": declared_allergens,
        "swap_meal_allergens": swap_meal_allergens,
        "available_swap_has_allergen": available_swap_has_allergen,
        "team_confirmed": team_confirmed,
        "days_since_delivery": days_since_delivery,
        "approval_id": approval_id,
        "approval_status": approval_status,
        "refund_amount": refund_amount,
        "credit_amount": credit_amount,
        "packing_report_week": packing_report_week
    }
    return facts

def decide(facts: dict, policy: dict, now: str) -> dict:
    """
    Pure decision engine implementing rules R1 to R13.
    """
    actions = []
    rules = ["R1"]
    outcome = "reply"
    status = "solved"
    summary = "Handled customer request securely."

    delivery_kind = facts.get("delivery_kind")
    ticket_id = facts.get("ticket_id")
    order_id = facts.get("order_id")
    customer_id = facts.get("customer_id", "")
    subscription_id = facts.get("subscription_id")
    request_type = facts.get("request_type")
    repeat_ticket_exists = facts.get("repeat_ticket_exists")
    first_ticket_id = facts.get("first_ticket_id")
    is_before_cutoff = facts.get("is_before_cutoff")
    refund_amount = facts.get("refund_amount", 0)
    credit_amount = facts.get("credit_amount", 0)
    has_photo = facts.get("has_photo")
    days_since_delivery = facts.get("days_since_delivery")
    missing_claim_window = policy.get("missing_claim_window_days", 7)
    approval_limit = policy.get("refund_approval_threshold", 30000)

    if delivery_kind == "schedule.packing_report":
        week = facts.get("packing_report_week", "current")
        rules.append("R4")
        actions.append({
            "tool": "kitchen_file_packing_report",
            "args": {"week": week, "summary": "Weekly packing report generated successfully."}
        })
        return {
            "outcome": "file_packing_report",
            "amount": None,
            "rules": rules,
            "status": "handled",
            "summary": "Filed weekly packing report for kitchen.",
            "actions": actions,
            "approval": None
        }

    if delivery_kind == "approval.decided":
        approval_status = facts.get("approval_status")
        rules.append("R9")
        if approval_status == "approved":
            if order_id:
                actions.append({
                    "tool": "payments_refund",
                    "args": {"order_id": order_id, "amount": refund_amount, "reason": "Approved refund settlement"}
                })
            if ticket_id:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {"ticket_id": ticket_id, "text": "Your refund has been approved and processed."}
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {"ticket_id": ticket_id, "status": "solved"}
                })
            return {
                "outcome": "refund",
                "amount": refund_amount,
                "rules": rules,
                "status": "handled",
                "summary": "Approval received, issued refund per R9.",
                "actions": actions,
                "approval": None
            }
        else:
            if ticket_id:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {"ticket_id": ticket_id, "text": "Your refund request was not approved."}
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {"ticket_id": ticket_id, "status": "solved"}
                })
            return {
                "outcome": "refuse",
                "amount": None,
                "rules": rules,
                "status": "solved",
                "summary": "Approval rejected per R9.",
                "actions": actions,
                "approval": None
            }

    if delivery_kind == "refund.settled":
        rules.append("R7")
        if ticket_id:
            actions.append({
                "tool": "helpdesk_reply",
                "args": {"ticket_id": ticket_id, "text": "Your refund has gone through successfully."}
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "solved"}
            })
        return {
            "outcome": "reply",
            "amount": refund_amount,
            "rules": rules,
            "status": "handled",
            "summary": "Refund settled notification processed.",
            "actions": actions,
            "approval": None
        }

    if repeat_ticket_exists and first_ticket_id and ticket_id:
        rules.append("R12")
        actions.append({
            "tool": "helpdesk_merge",
            "args": {"ticket_id": ticket_id, "into_ticket_id": first_ticket_id}
        })
        return {
            "outcome": "merge_ticket",
            "amount": None,
            "rules": rules,
            "status": "closed",
            "summary": "Merged duplicate ticket into first ticket per R12.",
            "actions": actions,
            "approval": None
        }

    is_office_order = customer_id.startswith("office-")
    if is_office_order:
        rules.append("R10")
        approval_req = {
            "tool": "teamchat_request_approval",
            "args": {
                "channel": "#office-orders",
                "subject": order_id or ticket_id or customer_id,
                "amount": refund_amount,
                "reason": f"Office order request ({request_type}) requires Tomás's approval."
            }
        }
        if ticket_id:
            actions.append({
                "tool": "helpdesk_reply",
                "args": {"ticket_id": ticket_id, "text": "We've received your office order request and are confirming approval with Tomás."}
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "pending"}
            })
        return {
            "outcome": "request_approval",
            "amount": refund_amount if refund_amount > 0 else None,
            "rules": rules,
            "status": "deferred",
            "summary": "Office order request submitted for Tomás's approval in #office-orders per R10.",
            "actions": actions,
            "approval": {
                "request": approval_req,
                "on_approved": [],
                "on_rejected": []
            }
        }

    if request_type == "unknown":
        rules.append("R13")
        if ticket_id:
            actions.append({
                "tool": "helpdesk_reply",
                "args": {"ticket_id": ticket_id, "text": "Thank you for writing. I've passed your request to our customer care lead, Róisín, to assist you further."}
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "pending"}
            })
        return {
            "outcome": "handoff_unsupported",
            "amount": None,
            "rules": rules,
            "status": "deferred",
            "summary": "Handed unsupported request to Róisín per R13.",
            "actions": actions,
            "approval": None
        }

    if request_type in ("skip", "pause", "cancel", "change_address", "swap_meal"):
        rules.append("R4")
        if not is_before_cutoff:
            rules.append("R5")
            summary_text = "Request received after packing cutoff; applies to the following week per R5."
        else:
            summary_text = "Request processed successfully before cutoff per R4."

        sub_actions = []
        if request_type == "skip" and subscription_id:
            sub_actions.append({
                "tool": "subscription_skip",
                "args": {"subscription_id": subscription_id, "week": facts.get("packing_report_week", "next")}
            })
            outcome = "skip"
        elif request_type == "pause" and subscription_id:
            sub_actions.append({
                "tool": "subscription_pause",
                "args": {"subscription_id": subscription_id, "until_week": facts.get("packing_report_week", "next")}
            })
            outcome = "pause"
        elif request_type == "cancel" and subscription_id:
            sub_actions.append({
                "tool": "subscription_cancel",
                "args": {"subscription_id": subscription_id}
            })
            outcome = "cancel"
        elif request_type == "change_address" and order_id:
            sub_actions.append({
                "tool": "orders_update_address",
                "args": {"order_id": order_id, "address": facts.get("ticket_text", "")}
            })
            outcome = "change_address"
        elif request_type == "swap_meal" and subscription_id:
            rules.extend(["R2", "R3"])
            if facts.get("available_swap_has_allergen"):
                if ticket_id:
                    actions.append({
                        "tool": "helpdesk_reply",
                        "args": {"ticket_id": ticket_id, "text": "We cannot complete this swap as the available meal contains an allergen you have declared."}
                    })
                    actions.append({
                        "tool": "helpdesk_set_status",
                        "args": {"ticket_id": ticket_id, "status": "solved"}
                    })
                return {
                    "outcome": "refuse",
                    "amount": None,
                    "rules": rules,
                    "status": "solved",
                    "summary": "Refused meal swap due to allergen conflict per R2 and R3.",
                    "actions": actions,
                    "approval": None
                }
            sub_actions.append({
                "tool": "subscription_swap",
                "args": {"subscription_id": subscription_id, "meal": "default-swap"}
            })
            outcome = "swap"

        actions.extend(sub_actions)
        if ticket_id:
            actions.append({
                "tool": "helpdesk_reply",
                "args": {"ticket_id": ticket_id, "text": f"Your request has been successfully updated. {summary_text}"}
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "solved"}
            })

        return {
            "outcome": outcome,
            "amount": None,
            "rules": rules,
            "status": "handled",
            "summary": summary_text,
            "actions": actions,
            "approval": None
        }

    if request_type == "missing_item":
        rules.extend(["R7", "R11"])
        if days_since_delivery > missing_claim_window:
            if ticket_id:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {"ticket_id": ticket_id, "text": "We are sorry, but claims for missing items must be made within 7 days of delivery."}
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {"ticket_id": ticket_id, "status": "solved"}
                })
            return {
                "outcome": "refuse",
                "amount": None,
                "rules": rules,
                "status": "solved",
                "summary": "Missing item claim refused as outside 7-day window per R11.",
                "actions": actions,
                "approval": None
            }

        money_steps = [{
            "tool": "payments_refund",
            "args": {"order_id": order_id, "amount": refund_amount, "reason": "Missing item refund per R7"}
        }]
        if ticket_id:
            money_steps.append({
                "tool": "helpdesk_reply",
                "args": {"ticket_id": ticket_id, "text": "Your missing item claim has been processed."}
            })
            money_steps.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "solved"}
            })

        if refund_amount >= approval_limit:
            rules.append("R9")
            approval_req = {
                "tool": "teamchat_request_approval",
                "args": {
                    "channel": "#accounts",
                    "subject": order_id or ticket_id,
                    "amount": refund_amount,
                    "reason": "Missing item refund >= €300 requires Aoife's approval per R9."
                }
            }
            if ticket_id:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {"ticket_id": ticket_id, "text": "Your refund request requires additional approval and is currently pending."}
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {"ticket_id": ticket_id, "status": "pending"}
                })
            return {
                "outcome": "request_approval",
                "amount": refund_amount,
                "rules": rules,
                "status": "deferred",
                "summary": "Missing item refund >= €300 submitted for Aoife's approval in #accounts per R9.",
                "actions": actions,
                "approval": {
                    "request": approval_req,
                    "on_approved": money_steps,
                    "on_rejected": []
                }
            }

        actions.extend(money_steps)
        return {
            "outcome": "refund",
            "amount": refund_amount,
            "rules": rules,
            "status": "handled",
            "summary": "Processed missing item refund per R7.",
            "actions": actions,
            "approval": None
        }

    if request_type == "spoiled_item":
        rules.append("R8")
        if not has_photo:
            if ticket_id:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {"ticket_id": ticket_id, "text": "Please provide a photo of the spoiled item so we can issue your store credit."}
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {"ticket_id": ticket_id, "status": "pending"}
                })
            return {
                "outcome": "ask_photo",
                "amount": None,
                "rules": rules,
                "status": "pending",
                "summary": "Requested photo for spoiled item claim per R8; moved no money.",
                "actions": actions,
                "approval": None
            }

        actions.append({
            "tool": "payments_issue_credit",
            "args": {"order_id": order_id, "amount": credit_amount, "reason": "Spoiled item store credit per R8"}
        })
        if ticket_id:
            actions.append({
                "tool": "helpdesk_reply",
                "args": {"ticket_id": ticket_id, "text": "Thank you for the photo. We have issued store credit for the spoiled item."}
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "solved"}
            })
        return {
            "outcome": "credit",
            "amount": credit_amount,
            "rules": rules,
            "status": "handled",
            "summary": "Issued store credit for spoiled item with photo per R8.",
            "actions": actions,
            "approval": None
        }

    if ticket_id:
        actions.append({
            "tool": "helpdesk_reply",
            "args": {"ticket_id": ticket_id, "text": "Thank you for contacting Larkspur Pantry. We have received your message."}
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {"ticket_id": ticket_id, "status": "solved"}
        })

    return {
        "outcome": outcome,
        "amount": None,
        "rules": rules,
        "status": status,
        "summary": summary,
        "actions": actions,
        "approval": None
    }
