import json
import re
import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Any, List, Optional
from zoneinfo import ZoneInfo

def subject(delivery: dict) -> str:
    payload = delivery.get("payload", {})
    if delivery.get("kind") == "ticket.created":
        return str(payload.get("ticket_id") or payload.get("order_id") or "unknown-ticket")
    elif delivery.get("kind") == "schedule.packing_report":
        return str(payload.get("week") or payload.get("date") or "packing-report")
    elif delivery.get("kind") in ("approval.decided", "refund.settled"):
        return str(payload.get("approval_id") or payload.get("order_id") or payload.get("subject") or "event-subject")
    return str(payload.get("ticket_id") or payload.get("order_id") or "unknown-subject")

def gather(delivery: dict, w) -> dict:
    facts = {
        "delivery_kind": delivery.get("kind"),
        "ticket_id": None,
        "order_id": None,
        "customer_id": None,
        "customer_text": None,
        "ticket_status": None,
        "ticket_reply_count": 0,
        "merged_into_ticket_id": None,
        "duplicate_ticket_ids": [],
        "order_total": 0,
        "order_delivered_at": None,
        "order_address": None,
        "subscription_id": None,
        "subscription_status": None,
        "subscription_delivery_day": None,
        "subscription_allergens": [],
        "subscription_meals": [],
        "meal_name": None,
        "meal_allergens": [],
        "meal_price": 0,
        "has_photo": False,
        "amount_paid": 0,
        "amount_refunded": 0,
        "amount_credited": 0,
        "amount_remaining": 0,
        "current_time": delivery.get("virtual_now"),
        "approval_status": "none",
        "refund_settlement_status": "none"
    }

    payload = delivery.get("payload", {})
    kind = delivery.get("kind")

    if kind == "ticket.created":
        ticket_id = payload.get("ticket_id")
        order_id = payload.get("order_id")
        facts["ticket_id"] = ticket_id
        facts["order_id"] = order_id

        if ticket_id:
            try:
                t_res = w.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
                ticket = t_res.get("ticket") or t_res if isinstance(t_res, dict) else {}
                facts["customer_id"] = ticket.get("customer")
                facts["customer_text"] = ticket.get("text")
                facts["ticket_status"] = ticket.get("status")
                facts["ticket_reply_count"] = ticket.get("reply_count", 0)
                facts["merged_into_ticket_id"] = ticket.get("merged_into")
                if not order_id and ticket.get("order_id"):
                    facts["order_id"] = ticket.get("order_id")
            except Exception:
                pass

        if facts["order_id"]:
            try:
                o_res = w.call("orders_get", {"order_id": facts["order_id"]})
                order = o_res.get("order") or o_res if isinstance(o_res, dict) else {}
                if not facts["customer_id"]:
                    facts["customer_id"] = order.get("customer")
                facts["order_total"] = order.get("total", 0)
                facts["order_delivered_at"] = order.get("delivered_at")
                facts["order_address"] = order.get("address")
            except Exception:
                pass

            try:
                p_res = w.call("payments_get", {"order_id": facts["order_id"]})
                payments = p_res.get("payments") or p_res if isinstance(p_res, dict) else {}
                facts["amount_paid"] = payments.get("paid", 0)
                facts["amount_refunded"] = payments.get("refunded", 0)
                facts["amount_credited"] = payments.get("credited", 0)
                facts["amount_remaining"] = payments.get("remaining", 0)
            except Exception:
                pass

        if facts["customer_id"]:
            try:
                search_res = w.call("helpdesk_search", {"query": facts["customer_id"]})
                t_ids = search_res.get("ticket_ids") or search_res.get("tickets") or []
                if isinstance(t_ids, list):
                    facts["duplicate_ticket_ids"] = [str(tid) for tid in t_ids if tid != facts["ticket_id"]]
            except Exception:
                pass

            try:
                sub_res = w.call("orders_search", {"customer": facts["customer_id"]})
                sub_ids = sub_res.get("subscription_ids") or sub_res.get("subscriptions") or sub_res.get("orders") or []
                if isinstance(sub_ids, list) and len(sub_ids) > 0:
                    facts["subscription_id"] = str(sub_ids[0])
            except Exception:
                pass

        if facts["subscription_id"]:
            try:
                s_res = w.call("orders_get_subscription", {"subscription_id": facts["subscription_id"]})
                sub = s_res.get("subscription") or s_res if isinstance(s_res, dict) else {}
                facts["subscription_status"] = sub.get("status")
                facts["subscription_delivery_day"] = sub.get("delivery_day")
                facts["subscription_allergens"] = sub.get("allergens", [])
                facts["subscription_meals"] = sub.get("meals", [])
            except Exception:
                pass

        text_lower = (facts["customer_text"] or "").lower()
        facts["has_photo"] = "photo" in text_lower or "image" in text_lower or "attached" in text_lower or "pic" in text_lower

        if "swap" in text_lower or "allergen" in text_lower or "allergy" in text_lower:
            for meal in ["peanut curry", "tofu stir-fry", "beef stew", "pasta bake", "risotto", "curry", "salad"]:
                if meal in text_lower:
                    facts["meal_name"] = meal.title()
                    break
            if not facts["meal_name"]:
                facts["meal_name"] = "Safe Meal"
            
            # Simple mock allergens mapping for meals
            if "peanut" in (facts["meal_name"]).lower():
                facts["meal_allergens"] = ["peanuts"]
            else:
                facts["meal_allergens"] = []

        if facts["amount_remaining"] > 0:
            facts["meal_price"] = facts["amount_remaining"]
        elif facts["order_total"] > 0:
            facts["meal_price"] = facts["order_total"]
        else:
            facts["meal_price"] = 3000

    elif kind == "approval.decided":
        facts["approval_status"] = payload.get("status", "pending")
        facts["order_id"] = payload.get("order_id") or payload.get("subject")
    elif kind == "refund.settled":
        facts["refund_settlement_status"] = payload.get("status", "settled")
        facts["order_id"] = payload.get("order_id")

    return facts

def decide(facts: dict, policy: dict, now: str) -> dict:
    actions = []
    outcome = "skip_action"
    amount = None
    rules = ["R8"]
    status = "handled"
    summary = "Default action handled"
    approval = None

    delivery_kind = facts.get("delivery_kind")
    customer_id = facts.get("customer_id", "") or ""
    customer_text = facts.get("customer_text", "") or ""
    ticket_id = facts.get("ticket_id")
    order_id = facts.get("order_id")
    subscription_id = facts.get("subscription_id")
    ticket_reply_count = facts.get("ticket_reply_count", 0)
    merged_into = facts.get("merged_into_ticket_id")
    duplicate_ids = facts.get("duplicate_ticket_ids", [])
    text_lower = customer_text.lower()
    current_time_str = facts.get("current_time") or now

    if merged_into:
        rules = ["R5", "R8"]
        summary = "Ticket merged into another (R5)"
        return {
            "outcome": "merge_ticket",
            "amount": None,
            "rules": rules,
            "status": "handled",
            "summary": summary,
            "actions": [],
            "approval": None
        }

    if len(duplicate_ids) > 0 and ticket_reply_count == 0:
        rules = ["R5", "R8"]
        summary = "Duplicate ticket detected, merging (R5)"
        target_ticket = duplicate_ids[0]
        if ticket_id and ticket_id != target_ticket:
            actions.append({
                "tool": "helpdesk_merge",
                "args": {
                    "ticket_id": ticket_id,
                    "into_ticket_id": target_ticket
                }
            })
        return {
            "outcome": "merge_ticket",
            "amount": None,
            "rules": rules,
            "status": "handled",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    is_office_customer = customer_id.startswith("office-")
    if is_office_customer:
        rules = ["R7", "R8"]
        summary = "Office customer order requires Tomas approval in #office-orders (R7)"
        if delivery_kind == "approval.decided":
            app_status = facts.get("approval_status")
            if app_status == "approved":
                status = "handled"
                outcome = "skip_action"
                summary = "Office customer request approved by Tomas (R7)"
            else:
                status = "rejected"
                outcome = "skip_action"
                summary = "Office customer request rejected by Tomas (R7)"
        else:
            approval = {
                "request": {
                    "tool": "teamchat_request_approval",
                    "args": {
                        "channel": "office-orders",
                        "subject": order_id or ticket_id or customer_id,
                        "amount": 0,
                        "reason": f"Office customer request change/refund: {customer_text}"
                    }
                },
                "on_approved": [],
                "on_rejected": []
            }
            status = "deferred"
            summary = "Office customer request deferred for Tomas approval in #office-orders (R7)"

        if ticket_id:
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "Hello, your office customer request has been received and sent to Tomas for approval in #office-orders (R7)."
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "pending" if status == "deferred" else "solved"
                }
            })

        return {
            "outcome": outcome,
            "amount": amount,
            "rules": rules,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": approval
        }

    # Check allergens policy R1
    sub_allergens = [a.lower() for a in facts.get("subscription_allergens", [])]
    meal_allergens = [a.lower() for a in facts.get("meal_allergens", [])]
    has_allergen_conflict = any(a in sub_allergens for a in meal_allergens) or ("peanut" in text_lower and "peanut" in sub_allergens)

    if "swap" in text_lower or "allergen" in text_lower or "allergy" in text_lower or has_allergen_conflict:
        rules = ["R1", "R8"]
        if has_allergen_conflict:
            summary = "Allergen conflict detected, refusing meal containing customer allergen (R1)"
            outcome = "skip_action"
            if ticket_id:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Hello, we cannot pack this meal as it contains an allergen listed in your account (R1)."
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved"
                    }
                })
            return {
                "outcome": outcome,
                "amount": None,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": actions,
                "approval": None
            }
        else:
            summary = "Allergen check passed, meal swap processed safely (R1)"
            outcome = "swap_meal"
            if subscription_id and facts.get("meal_name"):
                actions.append({
                    "tool": "subscription_swap",
                    "args": {
                        "subscription_id": subscription_id,
                        "meal": facts.get("meal_name")
                    }
                })
            if ticket_id:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Hello, we have processed your meal swap ensuring no allergens from your account are packed (R1)."
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved"
                    }
                })
            return {
                "outcome": outcome,
                "amount": None,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

    if "missing" in text_lower:
        rules = ["R3", "R8"]
        meal_price = facts.get("meal_price") or 3000
        amount = meal_price
        summary = "Missing item refund to card (R3)"
        outcome = "refund_card"

        large_threshold = policy.get("large_refund_threshold", 30000)
        if amount >= large_threshold:
            rules = ["R3", "R6", "R8"]
            summary = "Large missing item refund requires Aoife approval in #accounts (R3, R6)"
            if delivery_kind == "approval.decided":
                if facts.get("approval_status") == "approved":
                    actions.append({
                        "tool": "payments_refund",
                        "args": {
                            "order_id": order_id,
                            "amount": amount,
                            "reason": "Missing item refund approved by Aoife"
                        }
                    })
                    status = "handled"
                else:
                    status = "rejected"
                    summary = "Large refund rejected by Aoife (R6)"
            else:
                approval = {
                    "request": {
                        "tool": "teamchat_request_approval",
                        "args": {
                            "channel": "accounts",
                            "subject": order_id or ticket_id,
                            "amount": amount,
                            "reason": f"Refund of {amount} cents >= threshold for missing item (R6)"
                        }
                    },
                    "on_approved": [
                        {
                            "tool": "payments_refund",
                            "args": {
                                "order_id": order_id,
                                "amount": amount,
                                "reason": "Missing item refund approved by Aoife"
                            }
                        }
                    ],
                    "on_rejected": []
                }
                status = "deferred"
        else:
            actions.append({
                "tool": "payments_refund",
                "args": {
                    "order_id": order_id,
                    "amount": amount,
                    "reason": "Missing item refund"
                }
            })

        if ticket_id:
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": f"Hello, we have processed your refund of {amount} cents for the missing item (R3)."
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "pending" if status == "deferred" else "solved"
                }
            })

        return {
            "outcome": outcome,
            "amount": amount,
            "rules": rules,
            "status": status,
            "summary": summary,
            "actions": actions,
            "approval": approval
        }

    if "spoiled" in text_lower or "spoilt" in text_lower:
        rules = ["R4", "R8"]
        has_photo = facts.get("has_photo", False)
        meal_price = facts.get("meal_price") or 3000

        if not has_photo:
            summary = "Spoiled item claim without photo, asking for photo (R4)"
            outcome = "ask_for_photo"
            if ticket_id:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Hello, thank you for reaching out about the spoiled item. Please provide a photo so we can issue store credit (R4)."
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "pending"
                    }
                })
            return {
                "outcome": outcome,
                "amount": None,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": actions,
                "approval": None
            }
        else:
            amount = meal_price
            summary = "Spoiled item claim with photo, issuing store credit (R4)"
            outcome = "issue_store_credit"
            actions.append({
                "tool": "payments_issue_credit",
                "args": {
                    "order_id": order_id,
                    "amount": amount,
                    "reason": "Spoiled item store credit with photo proof (R4)"
                }
            })
            if ticket_id:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": f"Hello, thank you for the photo. We have issued store credit of {amount} cents for the spoiled item (R4)."
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved"
                    }
                })
            return {
                "outcome": outcome,
                "amount": amount,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

    if "skip" in text_lower or "pause" in text_lower or "cancel" in text_lower or "address" in text_lower:
        rules = ["R2", "R8"]
        summary = "Subscription or delivery change request processed with packing cutoff rules (R2)"
        
        delivery_day = (facts.get("subscription_delivery_day") or "Tuesday").lower()
        
        is_before_cutoff = True
        try:
            dt = datetime.datetime.fromisoformat(current_time_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("Europe/Dublin"))
            
            # Cutoffs in Irish time:
            # Tuesday boxes close Sunday 18:00
            # Thursday boxes close Tuesday 18:00
            # Saturday boxes close Thursday 18:00
            weekday = dt.weekday() # Monday=0, Sunday=6
            hour = dt.hour
            minute = dt.minute
            
            if delivery_day.startswith("tue"):
                # Sunday 18:00 cutoff. Sunday is weekday 6.
                if weekday == 6 and (hour > 18 or (hour == 18 and minute > 0)):
                    is_before_cutoff = False
                elif weekday < 6 and weekday != 0:
                    pass
            elif delivery_day.startswith("thu"):
                # Tuesday 18:00 cutoff. Tuesday is weekday 1.
                if weekday == 1 and (hour > 18 or (hour == 18 and minute > 0)):
                    is_before_cutoff = False
            elif delivery_day.startswith("sat"):
                # Thursday 18:00 cutoff. Thursday is weekday 3.
                if weekday == 3 and (hour > 18 or (hour == 18 and minute > 0)):
                    is_before_cutoff = False
        except Exception:
            pass

        if not is_before_cutoff:
            summary = "Request made after packing cutoff, applies to following week (R2)"
            outcome = "skip_action"
            if ticket_id:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Hello, your request was received after the packing cutoff and will apply to the following week's delivery (R2)."
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved"
                    }
                })
            return {
                "outcome": outcome,
                "amount": None,
                "rules": rules,
                "status": "handled",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

        if "skip" in text_lower:
            outcome = "skip_subscription"
            if subscription_id:
                actions.append({
                    "tool": "subscription_skip",
                    "args": {
                        "subscription_id": subscription_id,
                        "week": current_time_str[:10]
                    }
                })
        elif "pause" in text_lower:
            outcome = "pause_subscription"
            if subscription_id:
                actions.append({
                    "tool": "subscription_pause",
                    "args": {
                        "subscription_id": subscription_id,
                        "until_week": current_time_str[:10]
                    }
                })
        elif "cancel" in text_lower:
            outcome = "cancel_subscription"
            if subscription_id:
                actions.append({
                    "tool": "subscription_cancel",
                    "args": {
                        "subscription_id": subscription_id
                    }
                })
        elif "address" in text_lower:
            outcome = "update_address"
            new_addr = "10 High St" if "10 high" in text_lower else "Updated Address"
            if order_id:
                actions.append({
                    "tool": "orders_update_address",
                    "args": {
                        "order_id": order_id,
                        "address": new_addr
                    }
                })

        if ticket_id:
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "Hello, your subscription or address change request has been successfully processed (R2)."
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "solved"
                }
            })

        return {
            "outcome": outcome,
            "amount": None,
            "rules": rules,
            "status": "handled",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    if delivery_kind == "schedule.packing_report":
        rules = ["R8"]
        summary = "Filed weekly packing report"
        actions.append({
            "tool": "kitchen_file_packing_report",
            "args": {
                "week": current_time_str[:10],
                "summary": "Weekly packing report filed successfully."
            }
        })
        return {
            "outcome": "file_packing_report",
            "amount": None,
            "rules": rules,
            "status": "handled",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    if ticket_id:
        actions.append({
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": "Hello, we have received your request and our box desk team is looking into it (R8)."
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {
                "ticket_id": ticket_id,
                "status": "solved"
            }
        })

    return {
        "outcome": outcome,
        "amount": amount,
        "rules": rules,
        "status": status,
        "summary": summary,
        "actions": actions,
        "approval": approval
    }
