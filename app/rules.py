import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Any, List, Optional
from zoneinfo import ZoneInfo

IRISH_TZ = ZoneInfo("Europe/Dublin")


def subject(delivery: dict) -> str:
    kind = delivery.get("kind", "")
    payload = delivery.get("payload", {})
    if kind == "ticket.created":
        return str(payload.get("ticket_id", ""))
    elif kind == "schedule.packing_report":
        now = delivery.get("virtual_now", "")
        if now:
            dt = datetime.fromisoformat(now)
            week = dt.strftime("%Y-W%W")
            return f"packing_report_{week}"
        return "packing_report"
    elif kind in ("approval.decided", "refund.settled"):
        return str(payload.get("subject", ""))
    return ""


def _parse_ticket_text(text: str) -> dict:
    text_lower = text.lower()
    info = {}
    if any(w in text_lower for w in ["skip", "skip this week", "skip box"]):
        info["request_type"] = "skip"
    elif any(w in text_lower for w in ["pause", "pause my subscription", "hold"]):
        info["request_type"] = "pause"
    elif any(w in text_lower for w in ["cancel", "cancel my subscription", "stop"]):
        info["request_type"] = "cancel"
    elif any(w in text_lower for w in ["change address", "new address", "update address", "move"]):
        info["request_type"] = "change_address"
    elif any(w in text_lower for w in ["swap", "change meal", "replace meal", "different meal"]):
        info["request_type"] = "swap"
    elif any(w in text_lower for w in ["missing", "didn't get", "not delivered", "never arrived"]):
        info["request_type"] = "missing"
    elif any(w in text_lower for w in ["spoiled", "bad", "rotten", "off", "smells", "mouldy"]):
        info["request_type"] = "spoiled"
    else:
        info["request_type"] = "other"

    if info["request_type"] in ("missing", "spoiled"):
        patterns = [
            r"(?:missing|spoiled|bad)\s+(?:the\s+)?(.+?)(?:\.|$)",
            r"(?:my\s+)?(.+?)\s+(?:is\s+)?(?:missing|spoiled|bad)",
        ]
        for pat in patterns:
            m = re.search(pat, text_lower)
            if m:
                info["meal_name"] = m.group(1).strip()
                break

    info["has_photo"] = bool(re.search(r"photo\s+(?:attached|included|here)", text_lower, re.IGNORECASE))
    return info


def _get_cutoff_for_delivery_day(delivery_day: str, cutoffs: dict, current_time: datetime) -> Optional[datetime]:
    day_map = {"tuesday": "tue", "thursday": "thu", "saturday": "sat"}
    key = day_map.get(delivery_day.lower())
    if not key:
        return None
    cutoff_str = cutoffs.get(key)
    if not cutoff_str:
        return None
    parts = cutoff_str.split()
    if len(parts) != 2:
        return None
    day_abbr = parts[0][:3].lower()
    time_part = parts[1]
    day_num = {"sun": 6, "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5}.get(day_abbr, -1)
    if day_num == -1:
        return None
    days_ahead = (day_num - current_time.weekday()) % 7
    if days_ahead == 0:
        target_date = current_time.date()
    else:
        target_date = current_time.date() + timedelta(days=days_ahead)
    hour, minute = map(int, time_part.split(":"))
    cutoff_dt = datetime(target_date.year, target_date.month, target_date.day, hour, minute, tzinfo=IRISH_TZ)
    return cutoff_dt


def _next_week_identifier(delivery_day: str, now: datetime) -> str:
    """Return the ISO week string for the next delivery of the given day."""
    day_map = {"tuesday": 1, "thursday": 3, "saturday": 5}  # weekday numbers
    target_weekday = day_map.get(delivery_day.lower(), 1)
    days_ahead = (target_weekday - now.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7  # next week same day
    next_delivery = now + timedelta(days=days_ahead)
    iso = next_delivery.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _format_reply(text: str, rules: list) -> str:
    rule_str = ", ".join(rules)
    return f"{text} (Rules: {rule_str})"


def gather(delivery: dict, w) -> dict:
    kind = delivery.get("kind", "")
    payload = delivery.get("payload", {})
    virtual_now = delivery.get("virtual_now", datetime.now(IRISH_TZ).isoformat())
    facts = {
        "delivery_kind": kind,
        "ticket_id": None,
        "order_id": None,
        "customer_id": None,
        "subscription_id": None,
        "request_type": None,
        "ticket_text": None,
        "ticket_count_for_box": 1,
        "earlier_open_ticket_id": None,
        "delivery_day": None,
        "order_delivered_at": None,
        "ticket_created_at": None,
        "days_since_delivery": None,
        "current_time": virtual_now,
        "packing_cutoff_time": None,
        "is_after_cutoff": None,
        "meal_price": None,
        "meal_has_allergen": None,
        "has_photo": False,
        "refund_amount": None,
        "store_credit_amount": None,
        "order_paid_amount": None,
        "order_refunded_amount": None,
        "is_office_customer": False,
        "approval_status": "none",
        "decision": None,  # for approval webhooks
    }

    if kind == "ticket.created":
        ticket_id = payload.get("ticket_id")
        if not ticket_id:
            return facts
        facts["ticket_id"] = ticket_id
        ticket = w.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
        if not ticket:
            return facts
        facts["customer_id"] = ticket.get("customer")
        facts["order_id"] = ticket.get("order_id")
        facts["ticket_text"] = ticket.get("text", "")
        facts["ticket_created_at"] = ticket.get("created_at") or virtual_now
        merged_into = ticket.get("merged_into")
        if merged_into:
            facts["earlier_open_ticket_id"] = merged_into
            facts["ticket_count_for_box"] = 2
        else:
            if facts["order_id"]:
                try:
                    search_res = w.call("helpdesk_search", {"query": facts["order_id"]})
                    if search_res and "tickets" in search_res:
                        tickets = search_res["tickets"]
                        other_open = [t for t in tickets if t != ticket_id and ticket.get("status") in ("open", "pending")]
                        if other_open:
                            facts["earlier_open_ticket_id"] = other_open[0]
                            facts["ticket_count_for_box"] = 2
                except Exception:
                    pass

        order_id = facts["order_id"]
        if order_id:
            order = w.call("orders_get", {"order_id": order_id})
            if order:
                facts["customer_id"] = order.get("customer") or facts["customer_id"]
                facts["order_delivered_at"] = order.get("delivered_at")
                facts["order_paid_amount"] = order.get("total")
                try:
                    payment = w.call("payments_get", {"order_id": order_id})
                    if payment:
                        facts["order_refunded_amount"] = payment.get("refunded", 0)
                        facts["store_credit_amount"] = payment.get("credited", 0)
                except Exception:
                    pass

        sub_id = ticket.get("subscription_id")
        if not sub_id and facts["customer_id"]:
            try:
                orders_res = w.call("orders_search", {"customer": facts["customer_id"]})
                if orders_res and "orders" in orders_res:
                    first_order_id = orders_res["orders"][0]
                    first_order = w.call("orders_get", {"order_id": first_order_id})
                    if first_order:
                        sub_id = first_order.get("subscription_id")
            except Exception:
                pass
        if sub_id:
            facts["subscription_id"] = sub_id
            sub = w.call("orders_get_subscription", {"subscription_id": sub_id})
            if sub:
                facts["delivery_day"] = sub.get("delivery_day")
                if facts["request_type"] in ("missing", "spoiled") and facts.get("meal_name"):
                    meals = sub.get("meals", [])
                    for meal in meals:
                        if isinstance(meal, dict) and facts["meal_name"] in meal.get("name", "").lower():
                            facts["meal_price"] = meal.get("price")
                            break
                if facts["request_type"] == "swap":
                    text_lower = (facts["ticket_text"] or "").lower()
                    requested_meal = None
                    m = re.search(r"(?:swap|change)\s+(?:to\s+)?(.+?)(?:\.|$)", text_lower)
                    if m:
                        requested_meal = m.group(1).strip()
                    if requested_meal:
                        allergens = sub.get("allergens", [])
                        if any(allergen.lower() in requested_meal.lower() for allergen in allergens):
                            facts["meal_has_allergen"] = True
                        else:
                            facts["meal_has_allergen"] = False

        parsed = _parse_ticket_text(facts["ticket_text"] or "")
        if parsed.get("request_type") and not facts["request_type"]:
            facts["request_type"] = parsed["request_type"]
        facts["has_photo"] = parsed.get("has_photo", False) or facts["has_photo"]
        facts["meal_name"] = parsed.get("meal_name")

        if facts["customer_id"] and str(facts["customer_id"]).startswith("office-"):
            facts["is_office_customer"] = True

        if facts["order_delivered_at"] and facts["ticket_created_at"]:
            try:
                deliv = datetime.fromisoformat(facts["order_delivered_at"])
                ticket_time = datetime.fromisoformat(facts["ticket_created_at"])
                if deliv.tzinfo is None:
                    deliv = deliv.replace(tzinfo=IRISH_TZ)
                if ticket_time.tzinfo is None:
                    ticket_time = ticket_time.replace(tzinfo=IRISH_TZ)
                diff = ticket_time - deliv
                facts["days_since_delivery"] = diff.days
            except Exception:
                pass

        if facts["delivery_day"]:
            cutoffs_res = w.call("kitchen_get_cutoffs", {})
            if cutoffs_res:
                cutoffs = cutoffs_res.get("cutoffs", {})
                now = datetime.fromisoformat(virtual_now) if virtual_now else datetime.now(IRISH_TZ)
                if now.tzinfo is None:
                    now = now.replace(tzinfo=IRISH_TZ)
                cutoff_dt = _get_cutoff_for_delivery_day(facts["delivery_day"], cutoffs, now)
                if cutoff_dt:
                    facts["packing_cutoff_time"] = cutoff_dt.isoformat()
                    facts["is_after_cutoff"] = now >= cutoff_dt  # inclusive

    elif kind == "schedule.packing_report":
        facts["request_type"] = "report"
        facts["history"] = delivery.get("history", [])
    elif kind in ("approval.decided", "refund.settled"):
        facts.update(payload)
        facts["delivery_kind"] = kind
        # Ensure decision field from webhook
        if "decision" not in facts:
            facts["decision"] = payload.get("decision")
    return facts


def decide(facts: dict, policy: dict, now: str) -> dict:
    actions = []
    outcome = "skip_action"
    rules_used = []
    status = "handled"
    summary = ""
    approval = None

    request_type = facts.get("request_type")
    ticket_id = facts.get("ticket_id")
    order_id = facts.get("order_id")
    customer_id = facts.get("customer_id")
    is_office = facts.get("is_office_customer", False)
    is_after_cutoff = facts.get("is_after_cutoff", False)
    days_since_delivery = facts.get("days_since_delivery")
    meal_price = facts.get("meal_price")
    has_photo = facts.get("has_photo", False)
    meal_has_allergen = facts.get("meal_has_allergen")
    earlier_open_ticket_id = facts.get("earlier_open_ticket_id")
    ticket_count = facts.get("ticket_count_for_box", 1)
    delivery_kind = facts.get("delivery_kind")
    decision = facts.get("decision")

    # ---------- approval.decided ----------
    if delivery_kind == "approval.decided":
        if decision == "approved":
            # Re‑evaluate the original request: we have facts from the ticket
            # Apply R5 (missing refund) or R6 (spoiled credit) and R7/R8 checks
            # We assume the ticket was already checked and the approval was needed.
            # For simplicity, we refund/credit the meal_price if applicable.
            if request_type == "missing":
                amount = meal_price
                if amount and amount >= policy.get("approval_limit", 30000):
                    rules_used.extend(["R5", "R7"])
                    actions.append({
                        "tool": "payments_refund",
                        "args": {
                            "order_id": order_id,
                            "amount": amount,
                            "reason": "Missing item - approved",
                        }
                    })
                    reply = f"Your refund of €{amount/100:.2f} for the missing item has been processed."
                else:
                    # Should not happen if approval was needed, but handle
                    rules_used.append("R5")
                    actions.append({
                        "tool": "payments_refund",
                        "args": {
                            "order_id": order_id,
                            "amount": amount,
                            "reason": "Missing item - approved",
                        }
                    })
                    reply = f"Your refund of €{amount/100:.2f} for the missing item has been processed."
            elif request_type == "spoiled":
                # Spoiled gives store credit, not refund
                amount = meal_price
                rules_used.extend(["R6", "R7"])
                actions.append({
                    "tool": "payments_issue_credit",
                    "args": {
                        "order_id": order_id,
                        "amount": amount,
                        "reason": "Spoiled item - approved",
                    }
                })
                reply = f"Store credit of €{amount/100:.2f} has been issued for the spoiled item."
            elif request_type == "change_address" and is_office:
                # Office order change after approval
                # Update address (already requested)
                actions.append({
                    "tool": "orders_update_address",
                    "args": {
                        "order_id": order_id,
                        "address": facts.get("new_address", "Updated address"),
                    }
                })
                reply = "Your address change has been approved and applied."
            else:
                reply = "Your request has been approved."
                rules_used.append("R7" if is_office else "R7")
            actions.append({
                "tool": "helpdesk_reply",
                "args": {"ticket_id": ticket_id, "text": _format_reply(reply, rules_used)}
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "solved"}
            })
            outcome = "refund" if request_type == "missing" else "credit" if request_type == "spoiled" else "change_address"
            status = "handled"
            summary = "Approval granted, action taken."
        else:  # rejected
            reply = "Your request was not approved. No money has been moved."
            if is_office:
                reply += " Please contact office orders support for further assistance."
            rules_used.append("R8" if is_office else "R7")
            actions.append({
                "tool": "helpdesk_reply",
                "args": {"ticket_id": ticket_id, "text": _format_reply(reply, rules_used)}
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "solved"}
            })
            outcome = "decline"
            status = "handled"
            summary = "Approval rejected, customer informed."
        return {
            "outcome": outcome,
            "amount": None,
            "rules": rules_used,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # ---------- refund.settled ----------
    if delivery_kind == "refund.settled":
        # Update ticket to solved and inform customer
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": _format_reply("Your refund has been settled.", ["R5"])
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {"ticket_id": ticket_id, "status": "solved"}
        })
        outcome = "skip_action"
        status = "handled"
        summary = "Refund settlement processed."
        return {
            "outcome": outcome,
            "amount": None,
            "rules": ["R5"],
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # ---------- scheduled packing report ----------
    if delivery_kind == "schedule.packing_report":
        history = facts.get("history", [])
        skip_count = sum(1 for h in history if h.get("outcome") == "skip")
        swap_count = sum(1 for h in history if h.get("outcome") == "swap")
        cancel_count = sum(1 for h in history if h.get("outcome") == "cancel")
        refund_total = sum(h.get("amount", 0) for h in history if h.get("outcome") == "refund")
        summary_lines = [
            f"Packing report for week ending {now[:10]}",
            f"Skips: {skip_count}",
            f"Swaps: {swap_count}",
            f"Cancellations: {cancel_count}",
            f"Total refunds: {refund_total} cents"
        ]
        summary_text = "\n".join(summary_lines)
        actions.append({
            "tool": "kitchen_file_packing_report",
            "args": {
                "week": now[:10],
                "summary": summary_text,
            }
        })
        outcome = "file_packing_report"
        status = "handled"
        summary = "Packing report filed."
        return {
            "outcome": outcome,
            "amount": None,
            "rules": ["R1"],
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # ---------- ticket.created ----------
    # Duplicate merge (R9)
    if ticket_count > 1 and earlier_open_ticket_id and ticket_id:
        rules_used.append("R9")
        actions.append({
            "tool": "helpdesk_merge",
            "args": {
                "ticket_id": ticket_id,
                "into_ticket_id": earlier_open_ticket_id,
            }
        })
        reply_text = "Your request has been merged into an earlier ticket for the same box. We'll handle it there."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": _format_reply(reply_text, ["R9"]),
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {
                "ticket_id": ticket_id,
                "status": "closed",
            }
        })
        outcome = "merge_ticket"
        status = "handled"
        summary = "Merged duplicate ticket into earlier one."
        return {
            "outcome": outcome,
            "amount": None,
            "rules": rules_used,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # Unhandled request type -> R12
    if request_type not in ("skip", "pause", "cancel", "change_address", "swap", "missing", "spoiled"):
        rules_used.append("R12")
        actions.append({
            "tool": "teamchat_post",
            "args": {
                "channel": "teamchat",
                "text": f"Unhandled request type: {request_type} on ticket {ticket_id}. Please review.",
            }
        })
        reply_text = "We've received your request and have passed it to our team for review."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": _format_reply(reply_text, rules_used),
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {"ticket_id": ticket_id, "status": "pending"}
        })
        outcome = "handoff_teamchat"
        status = "deferred"
        summary = "Handed off to team for unhandled request type."
        return {
            "outcome": outcome,
            "amount": None,
            "rules": rules_used,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # R10: missing/spoiled claim window (7 days)
    if request_type in ("missing", "spoiled"):
        window = policy.get("missing_item_claim_window", 7)
        if days_since_delivery is not None and days_since_delivery > window:
            rules_used.append("R10")
            reply_text = f"Sorry, your claim for a {request_type} item is beyond the 7-day window from delivery."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": _format_reply(reply_text, ["R10"]),
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "solved"}
            })
            outcome = "decline"
            status = "handled"
            summary = "Claim denied due to 7-day window."
            return {
                "outcome": outcome,
                "amount": None,
                "rules": rules_used,
                "status": status,
                "summary": summary,
                "actions": actions,
                "approval": None
            }

    # Now handle each request type
    # Skip, pause, cancel, change_address, swap, missing, spoiled

    # --- SKIP ---
    if request_type == "skip":
        rules_used.append("R1")
        if is_after_cutoff:
            rules_used.append("R2")
            # Skip applies to next week
            now_dt = datetime.fromisoformat(now) if now else datetime.now(IRISH_TZ)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=IRISH_TZ)
            delivery_day = facts.get("delivery_day", "Tuesday")
            next_week = _next_week_identifier(delivery_day, now_dt)
            actions.append({
                "tool": "subscription_skip",
                "args": {
                    "subscription_id": facts["subscription_id"],
                    "week": next_week,
                }
            })
            reply_text = f"Your skip request has been applied to the following week's box (week {next_week}) as the cutoff for this week had passed."
        else:
            # Apply to this week's box
            now_dt = datetime.fromisoformat(now) if now else datetime.now(IRISH_TZ)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=IRISH_TZ)
            delivery_day = facts.get("delivery_day", "Tuesday")
            current_week = _next_week_identifier(delivery_day, now_dt)  # this week's identifier
            actions.append({
                "tool": "subscription_skip",
                "args": {
                    "subscription_id": facts["subscription_id"],
                    "week": current_week,
                }
            })
            reply_text = "Your box has been skipped for this week."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": _format_reply(reply_text, rules_used),
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {"ticket_id": ticket_id, "status": "solved"}
        })
        outcome = "skip"
        status = "handled"
        summary = "Skip applied."
        return {
            "outcome": outcome,
            "amount": None,
            "rules": rules_used,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # --- PAUSE ---
    if request_type == "pause":
        rules_used.append("R1")
        # Similar to skip but with pause tool
        now_dt = datetime.fromisoformat(now) if now else datetime.now(IRISH_TZ)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=IRISH_TZ)
        delivery_day = facts.get("delivery_day", "Tuesday")
        # For pause we need an until_week; use next week as simple default
        until_week = _next_week_identifier(delivery_day, now_dt + timedelta(weeks=1))
        actions.append({
            "tool": "subscription_pause",
            "args": {
                "subscription_id": facts["subscription_id"],
                "until_week": until_week,
            }
        })
        reply_text = "Your subscription has been paused."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": _format_reply(reply_text, rules_used),
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {"ticket_id": ticket_id, "status": "solved"}
        })
        outcome = "pause"
        status = "handled"
        summary = "Pause applied."
        return {
            "outcome": outcome,
            "amount": None,
            "rules": rules_used,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # --- CANCEL ---
    if request_type == "cancel":
        rules_used.append("R1")
        actions.append({
            "tool": "subscription_cancel",
            "args": {
                "subscription_id": facts["subscription_id"],
            }
        })
        reply_text = "Your subscription has been cancelled."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": _format_reply(reply_text, rules_used),
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {"ticket_id": ticket_id, "status": "solved"}
        })
        outcome = "cancel"
        status = "handled"
        summary = "Cancellation applied."
        return {
            "outcome": outcome,
            "amount": None,
            "rules": rules_used,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # --- CHANGE ADDRESS ---
    if request_type == "change_address":
        rules_used.append("R1")
        # Extract new address from text (simplified)
        text = facts.get("ticket_text", "")
        # Heuristic: after "to" or "new address" etc.
        address_match = re.search(r"(?:to|new address[:\s]+)(.+)", text, re.IGNORECASE)
        new_address = address_match.group(1).strip() if address_match else "Updated address"
        if is_after_cutoff:
            rules_used.append("R2")
            rules_used.append("R3")
            # Change applies to following week – update subscription address if possible,
            # otherwise hand to team. Since no subscription address tool, we hand off.
            actions.append({
                "tool": "teamchat_post",
                "args": {
                    "channel": "teamchat",
                    "text": f"Address change after cutoff for ticket {ticket_id}: new address '{new_address}'. Please update for next week's box.",
                }
            })
            reply_text = f"Your address change request is after the packing cutoff. It will be applied to the following week's delivery. Our team will handle the update."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": _format_reply(reply_text, rules_used),
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "pending"}
            })
            outcome = "handoff_teamchat"
            status = "deferred"
            summary = "Address change after cutoff, handed to team."
        else:
            # Before cutoff – apply now
            actions.append({
                "tool": "orders_update_address",
                "args": {
                    "order_id": order_id,
                    "address": new_address,
                }
            })
            # Mid-shift change requires report_change_live
            actions.append({
                "tool": "report_change_live",
                "args": {
                    "order_id": order_id,
                }
            })
            reply_text = f"Your delivery address has been updated to: {new_address}"
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": _format_reply(reply_text, rules_used),
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "solved"}
            })
            outcome = "change_address"
            status = "handled"
            summary = "Address changed and reported live."
        return {
            "outcome": outcome,
            "amount": None,
            "rules": rules_used,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # --- SWAP ---
    if request_type == "swap":
        rules_used.append("R1")
        # Check allergen (R4)
        if meal_has_allergen:
            rules_used.append("R4")
            reply_text = "Sorry, we cannot swap to a meal that contains an allergen declared on your subscription. Please choose a different meal."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": _format_reply(reply_text, ["R4"]),
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "solved"}
            })
            outcome = "refuse_swap"
            status = "handled"
            summary = "Swap refused due to allergen."
            return {
                "outcome": outcome,
                "amount": None,
                "rules": rules_used,
                "status": status,
                "summary": summary,
                "actions": actions,
                "approval": None
            }
        # If after cutoff, apply to next week (R2)
        if is_after_cutoff:
            rules_used.append("R2")
            # We still perform the swap on the subscription, it will affect next box
            actions.append({
                "tool": "subscription_swap",
                "args": {
                    "subscription_id": facts["subscription_id"],
                    "meal": facts.get("meal_name", "requested meal"),
                }
            })
            reply_text = "Your meal swap has been applied to the following week's box as the cutoff for this week had passed."
        else:
            actions.append({
                "tool": "subscription_swap",
                "args": {
                    "subscription_id": facts["subscription_id"],
                    "meal": facts.get("meal_name", "requested meal"),
                }
            })
            reply_text = "Your meal has been swapped for this week's box."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": _format_reply(reply_text, rules_used),
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {"ticket_id": ticket_id, "status": "solved"}
        })
        outcome = "swap"
        status = "handled"
        summary = "Swap applied."
        return {
            "outcome": outcome,
            "amount": None,
            "rules": rules_used,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # --- MISSING ---
    if request_type == "missing":
        rules_used.append("R5")
        amount = meal_price
        if amount is None:
            # No meal price found – hand to person
            rules_used.append("R12")
            actions.append({
                "tool": "teamchat_post",
                "args": {
                    "channel": "teamchat",
                    "text": f"Missing item on ticket {ticket_id}: cannot determine meal price. Please handle manually.",
                }
            })
            reply_text = "We're looking into your missing item and will get back to you."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": _format_reply(reply_text, rules_used),
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "pending"}
            })
            outcome = "handoff_teamchat"
            status = "deferred"
            summary = "Missing item: price unknown, handed off."
            return {
                "outcome": outcome,
                "amount": None,
                "rules": rules_used,
                "status": status,
                "summary": summary,
                "actions": actions,
                "approval": None
            }
        # Check office customer (R8)
        if is_office:
            rules_used.append("R8")
            # Need Tomás approval
            approval_request = {
                "tool": "teamchat_request_approval",
                "args": {
                    "channel": "#office-orders",
                    "subject": ticket_id,
                    "amount": amount,
                    "reason": f"Refund for missing item on office order {order_id}",
                }
            }
            approval = {
                "request": approval_request,
                "on_approved": [
                    {
                        "tool": "payments_refund",
                        "args": {
                            "order_id": order_id,
                            "amount": amount,
                            "reason": "Missing item - office order approved",
                        }
                    }
                ],
                "on_rejected": [
                    {
                        "tool": "helpdesk_reply",
                        "args": {
                            "ticket_id": ticket_id,
                            "text": _format_reply("Your refund request was not approved.", ["R8"]),
                        }
                    },
                    {
                        "tool": "helpdesk_set_status",
                        "args": {"ticket_id": ticket_id, "status": "solved"}
                    }
                ]
            }
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": _format_reply("Your refund request has been sent for approval to Tomás.", rules_used),
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "pending"}
            })
            outcome = "request_approval_office"
            status = "deferred"
            summary = "Office order refund pending approval."
            return {
                "outcome": outcome,
                "amount": amount,
                "rules": rules_used,
                "status": status,
                "summary": summary,
                "actions": actions,
                "approval": approval
            }
        # Check if amount >= threshold (R7)
        threshold = policy.get("approval_limit", 30000)
        if amount >= threshold:
            rules_used.append("R7")
            approval_request = {
                "tool": "teamchat_request_approval",
                "args": {
                    "channel": "#accounts",
                    "subject": ticket_id,
                    "amount": amount,
                    "reason": f"Refund for missing item on order {order_id}",
                }
            }
            approval = {
                "request": approval_request,
                "on_approved": [
                    {
                        "tool": "payments_refund",
                        "args": {
                            "order_id": order_id,
                            "amount": amount,
                            "reason": "Missing item - approved",
                        }
                    }
                ],
                "on_rejected": [
                    {
                        "tool": "helpdesk_reply",
                        "args": {
                            "ticket_id": ticket_id,
                            "text": _format_reply("Your refund request was not approved.", ["R7"]),
                        }
                    },
                    {
                        "tool": "helpdesk_set_status",
                        "args": {"ticket_id": ticket_id, "status": "solved"}
                    }
                ]
            }
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": _format_reply("Your refund request has been sent for approval to Aoife.", rules_used),
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "pending"}
            })
            outcome = "request_approval_accounts"
            status = "deferred"
            summary = "Refund pending Aoife's approval."
            return {
                "outcome": outcome,
                "amount": amount,
                "rules": rules_used,
                "status": status,
                "summary": summary,
                "actions": actions,
                "approval": approval
            }
        # Otherwise, direct refund
        actions.append({
            "tool": "payments_refund",
            "args": {
                "order_id": order_id,
                "amount": amount,
                "reason": "Missing item",
            }
        })
        reply_text = f"A refund of €{amount/100:.2f} for the missing item has been issued to your card."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": _format_reply(reply_text, rules_used),
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {"ticket_id": ticket_id, "status": "solved"}
        })
        outcome = "refund"
        status = "handled"
        summary = "Refund issued for missing item."
        return {
            "outcome": outcome,
            "amount": amount,
            "rules": rules_used,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # --- SPOILED ---
    if request_type == "spoiled":
        rules_used.append("R6")
        if not has_photo:
            # Need photo
            rules_used.append("R6")
            reply_text = "We need a photo of the spoiled item to process store credit. Please reply with a photo."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": _format_reply(reply_text, rules_used),
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "pending"}
            })
            outcome = "ask_customer_photo"
            status = "deferred"
            summary = "Waiting for photo of spoiled item."
            return {
                "outcome": outcome,
                "amount": None,
                "rules": rules_used,
                "status": status,
                "summary": summary,
                "actions": actions,
                "approval": None
            }
        amount = meal_price
        if amount is None:
            rules_used.append("R12")
            actions.append({
                "tool": "teamchat_post",
                "args": {
                    "channel": "teamchat",
                    "text": f"Spoiled item on ticket {ticket_id}: cannot determine meal price. Please handle manually.",
                }
            })
            reply_text = "We're looking into your spoiled item and will get back to you."
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": _format_reply(reply_text, rules_used),
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "pending"}
            })
            outcome = "handoff_teamchat"
            status = "deferred"
            summary = "Spoiled item: price unknown, handed off."
            return {
                "outcome": outcome,
                "amount": None,
                "rules": rules_used,
                "status": status,
                "summary": summary,
                "actions": actions,
                "approval": None
            }
        # Store credit is not cash refund, so no approval needed per rules (only refunds >=300 need approval)
        # But office orders still need approval (R8)
        if is_office:
            rules_used.append("R8")
            approval_request = {
                "tool": "teamchat_request_approval",
                "args": {
                    "channel": "#office-orders",
                    "subject": ticket_id,
                    "amount": amount,
                    "reason": f"Store credit for spoiled item on office order {order_id}",
                }
            }
            approval = {
                "request": approval_request,
                "on_approved": [
                    {
                        "tool": "payments_issue_credit",
                        "args": {
                            "order_id": order_id,
                            "amount": amount,
                            "reason": "Spoiled item - office order approved",
                        }
                    }
                ],
                "on_rejected": [
                    {
                        "tool": "helpdesk_reply",
                        "args": {
                            "ticket_id": ticket_id,
                            "text": _format_reply("Your store credit request was not approved.", ["R8"]),
                        }
                    },
                    {
                        "tool": "helpdesk_set_status",
                        "args": {"ticket_id": ticket_id, "status": "solved"}
                    }
                ]
            }
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": _format_reply("Your store credit request has been sent for approval to Tomás.", rules_used),
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {"ticket_id": ticket_id, "status": "pending"}
            })
            outcome = "request_approval_office"
            status = "deferred"
            summary = "Office order store credit pending approval."
            return {
                "outcome": outcome,
                "amount": amount,
                "rules": rules_used,
                "status": status,
                "summary": summary,
                "actions": actions,
                "approval": approval
            }
        # Issue store credit directly
        actions.append({
            "tool": "payments_issue_credit",
            "args": {
                "order_id": order_id,
                "amount": amount,
                "reason": "Spoiled item",
            }
        })
        reply_text = f"Store credit of €{amount/100:.2f} has been issued for the spoiled item."
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": _format_reply(reply_text, rules_used),
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {"ticket_id": ticket_id, "status": "solved"}
        })
        outcome = "credit"
        status = "handled"
        summary = "Store credit issued for spoiled item."
        return {
            "outcome": outcome,
            "amount": amount,
            "rules": rules_used,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # Fallback – R12
    rules_used.append("R12")
    actions.append({
        "tool": "teamchat_post",
        "args": {
            "channel": "teamchat",
            "text": f"Ticket {ticket_id}: no rule covered request type '{request_type}'. Please handle manually.",
        }
    })
    reply_text = "We've received your request and have passed it to our team for review."
    actions.append({
        "tool": "helpdesk_reply",
        "args": {
            "ticket_id": ticket_id,
            "text": _format_reply(reply_text, rules_used),
        }
    })
    actions.append({
        "tool": "helpdesk_set_status",
        "args": {"ticket_id": ticket_id, "status": "pending"}
    })
    outcome = "handoff_teamchat"
    status = "deferred"
    summary = "Unhandled request handed to team."
    return {
        "outcome": outcome,
        "amount": None,
        "rules": rules_used,
        "status": status,
        "summary": summary,
        "actions": actions,
        "approval": None
    }
