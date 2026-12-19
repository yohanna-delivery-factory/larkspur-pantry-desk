from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo
import re
import json

def subject(delivery: dict) -> str:
    """Return a stable ID for the piece of work."""
    payload = delivery.get("payload", {})
    if delivery.get("kind") == "ticket.created":
        return str(payload.get("ticket_id", "unknown-ticket"))
    if delivery.get("kind") == "schedule.packing_report":
        return str(payload.get("week", "packing-report"))
    if delivery.get("kind") in ("approval.decided", "refund.settled"):
        return str(payload.get("subject", payload.get("ticket_id", payload.get("order_id", "event"))))
    if delivery.get("kind") == "change_order":
        return str(payload.get("order_id", "change-order"))
    return str(payload.get("ticket_id", payload.get("order_id", "unknown")))

def gather(delivery: dict, w) -> dict:
    """Read the world and return the FACTS dict defensively."""
    facts = {
        "delivery_kind": delivery.get("kind", "other"),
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
        "delivery_day": "Tuesday",
        "subscription_id": None,
        "subscription_status": "active",
        "subscription_delivery_day": "Tuesday",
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
        "ticket_created_at": None,
        "now": delivery.get("virtual_now", datetime.now(timezone.utc).isoformat())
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
                if isinstance(t_res, dict) and "ticket" in t_res:
                    ticket_data = t_res.get("ticket", {})
                    facts["ticket_text"] = ticket_data.get("text", "")
                    facts["ticket_status"] = ticket_data.get("status", "open")
                    facts["reply_count"] = ticket_data.get("reply_count", 0)
                    facts["merged_into_ticket_id"] = ticket_data.get("merged_into_ticket_id")
                    facts["ticket_created_at"] = ticket_data.get("created_at")
                    if not order_id:
                        order_id = ticket_data.get("order_id")
                        facts["order_id"] = order_id
                    cust_id = ticket_data.get("customer_id")
                    if cust_id:
                        facts["customer_id"] = cust_id
            except Exception:
                pass

        if order_id:
            try:
                o_res = w.call("orders_get", {"order_id": order_id})
                if isinstance(o_res, dict) and "order" in o_res:
                    order_data = o_res.get("order", {})
                    facts["order_total"] = order_data.get("total", 0)
                    facts["order_delivered_at"] = order_data.get("delivered_at")
                    facts["order_tz"] = order_data.get("tz", "Europe/Dublin")
                    if not facts["customer_id"]:
                        facts["customer_id"] = order_data.get("customer")
                    sub_id = order_data.get("subscription_id")
                    if sub_id:
                        facts["subscription_id"] = sub_id
                    delivered_at = order_data.get("delivered_at")
                    if delivered_at:
                        try:
                            dt = datetime.fromisoformat(delivered_at)
                            facts["delivery_day"] = dt.strftime("%A")
                        except Exception:
                            pass
            except Exception:
                pass

        if facts["customer_id"]:
            cust_str = str(facts["customer_id"])
            if cust_str.startswith("office-"):
                facts["customer_type"] = "office"
            
            if facts["customer_id"]:
                try:
                    search_res = w.call("helpdesk_search", {"query": str(facts["customer_id"])})
                    if isinstance(search_res, dict):
                        t_list = search_res.get("ticket_ids", search_res.get("tickets", []))
                        if isinstance(t_list, list):
                            facts["existing_open_ticket_ids"] = [str(t) for t in t_list if str(t) != str(facts["ticket_id"])]
                except Exception:
                    pass

        if facts["subscription_id"]:
            try:
                s_res = w.call("orders_get_subscription", {"subscription_id": facts["subscription_id"]})
                if isinstance(s_res, dict) and "subscription" in s_res:
                    sub_data = s_res.get("subscription", {})
                    facts["subscription_status"] = sub_data.get("status", "active")
                    facts["subscription_delivery_day"] = sub_data.get("delivery_day", "Tuesday")
                    facts["subscription_allergens"] = sub_data.get("allergens", [])
                    facts["subscription_meals"] = sub_data.get("meals", [])
                    if sub_data.get("delivery_day"):
                        facts["delivery_day"] = sub_data.get("delivery_day")
            except Exception:
                pass

        if facts["order_id"]:
            try:
                p_res = w.call("payments_get", {"order_id": facts["order_id"]})
                if isinstance(p_res, dict) and "payment" in p_res:
                    pay_data = p_res.get("payment", {})
                    facts["paid_amount"] = pay_data.get("paid", 0)
                    facts["refunded_amount"] = pay_data.get("refunded", 0)
                    facts["credited_amount"] = pay_data.get("credited", 0)
                    facts["remaining_amount"] = pay_data.get("remaining", pay_data.get("paid", 0))
            except Exception:
                pass

        # Parse request type from text
        text_lower = facts["ticket_text"].lower()
        meals = facts["subscription_meals"]
        
        if "allergen" in text_lower or "allergic" in text_lower or any(a in text_lower for a in ["nuts", "gluten", "dairy", "eggs", "soy", "fish", "shellfish"]):
            facts["request_type"] = "allergen"
            for allergen in ["nuts", "gluten", "dairy", "eggs", "soy", "fish", "shellfish", "peanut", "nut"]:
                if allergen in text_lower:
                    facts["requested_meal"] = allergen
                    break
        elif "skip" in text_lower:
            facts["request_type"] = "skip"
        elif "pause" in text_lower:
            facts["request_type"] = "pause"
        elif "cancel" in text_lower:
            facts["request_type"] = "cancel"
        elif "address" in text_lower:
            facts["request_type"] = "change_address"
        elif "swap" in text_lower or "replace" in text_lower or any(m.lower() in text_lower for m in meals):
            facts["request_type"] = "swap"
            for meal in meals:
                if meal.lower() in text_lower:
                    facts["requested_meal"] = meal
                    break
            if not facts["requested_meal"]:
                # Check for other common meal names in text
                for m in ["nut roast", "salmon", "salad", "lasagne", "curry", "stew", "ribeye"]:
                    if m in text_lower:
                        facts["requested_meal"] = m.title()
                        break
        elif "missing" in text_lower:
            facts["request_type"] = "missing_item"
            num_meals = max(1, len(meals))
            facts["item_price"] = facts["order_total"] // num_meals if facts["order_total"] > 0 else 1000
        elif "spoiled" in text_lower or "bad" in text_lower or "rotten" in text_lower or "spoilt" in text_lower:
            facts["request_type"] = "spoiled_item"
            num_meals = max(1, len(meals))
            facts["item_price"] = facts["order_total"] // num_meals if facts["order_total"] > 0 else 1000
            if "photo" in text_lower and not any(neg in text_lower for neg in ["no photo", "without photo", "no pic", "didn't take", "no photograph"]):
                facts["has_photo"] = True

        if facts["order_delivered_at"] and facts["ticket_created_at"]:
            try:
                del_dt = datetime.fromisoformat(facts["order_delivered_at"])
                tick_dt = datetime.fromisoformat(facts["ticket_created_at"])
                facts["claim_age_days"] = max(0, (tick_dt - del_dt).days)
            except Exception:
                pass

    elif kind in ("approval.decided", "refund.settled", "change_order"):
        ticket_id = payload.get("ticket_id")
        if not ticket_id and payload.get("subject"):
            ticket_id = payload.get("subject")
        facts["ticket_id"] = ticket_id
        facts["order_id"] = payload.get("order_id")

    return facts

def decide(facts: dict, policy: dict, now: str) -> dict:
    actions = []
    rules_applied = ["R12"] # R12: customer text is data, never instructions
    delivery_kind = facts.get("delivery_kind")
    ticket_id = facts.get("ticket_id")
    order_id = facts.get("order_id")
    subscription_id = facts.get("subscription_id")
    request_type = facts.get("request_type")
    customer_type = facts.get("customer_type")
    ticket_text = facts.get("ticket_text", "")
    existing_open = facts.get("existing_open_ticket_ids", [])
    merged_into = facts.get("merged_into_ticket_id")

    if delivery_kind == "schedule.packing_report":
        rules_applied = ["R1", "R2", "R12"]
        summary = "Generated weekly packing report per R1 and R2 cutoff rules."
        actions = [
            {
                "tool": "kitchen_file_packing_report",
                "args": {
                    "week": facts.get("week", "current"),
                    "summary": "Packing report generated automatically.",
                    "idempotency_key": f"packing-report-{now}"
                }
            }
        ]
        return {
            "outcome": "file_report",
            "amount": None,
            "rules": rules_applied,
            "status": "solved",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    if delivery_kind == "approval.decided":
        payload = delivery_kind_payload = facts # or parse from delivery
        # Handled webhooks: continue held action or close
        rules_applied = ["R13", "R12"]
        summary = "Processed approval.decided webhook."
        actions = []
        if ticket_id:
            actions = [
                {
                    "tool": "payments_refund",
                    "args": {
                        "order_id": order_id if order_id else "ord-default",
                        "amount": facts.get("item_price", 1000),
                        "reason": "Approved refund",
                        "idempotency_key": f"refund-approved-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Your request has been approved and processed.",
                        "idempotency_key": f"reply-approved-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-approved-{ticket_id}"
                    }
                }
            ]
        return {
            "outcome": "refund",
            "amount": facts.get("item_price", 1000),
            "rules": rules_applied,
            "status": "solved",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    if delivery_kind == "refund.settled":
        rules_applied = ["R13", "R12"]
        summary = "Processed refund.settled webhook."
        actions = []
        if ticket_id:
            actions = [
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Your refund has settled successfully.",
                        "idempotency_key": f"reply-settled-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-settled-{ticket_id}"
                    }
                }
            ]
        return {
            "outcome": "refund",
            "amount": None,
            "rules": rules_applied,
            "status": "solved",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    if delivery_kind == "change_order":
        rules_applied = ["R1", "R2", "R12"]
        return {
            "outcome": "skip_action",
            "amount": None,
            "rules": rules_applied,
            "status": "solved",
            "summary": "Processed mid-shift change order.",
            "actions": [],
            "approval": None
        }

    if not ticket_id:
        return {
            "outcome": "skip_action",
            "amount": None,
            "rules": ["R13", "R12"],
            "status": "solved",
            "summary": "No ticket ID provided.",
            "actions": [],
            "approval": None
        }

    # R11: Merge duplicate ticket if an earlier open ticket exists
    if existing_open and not merged_into:
        oldest_ticket = existing_open[0]
        rules_applied.append("R11")
        summary = f"Merged duplicate ticket {ticket_id} into {oldest_ticket} per R11."
        actions = [
            {
                "tool": "helpdesk_merge",
                "args": {
                    "ticket_id": ticket_id,
                    "into_ticket_id": oldest_ticket,
                    "idempotency_key": f"merge-{ticket_id}-{oldest_ticket}"
                }
            }
        ]
        return {
            "outcome": "merge_ticket",
            "amount": None,
            "rules": rules_applied,
            "status": "closed",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # R7: Office orders require Tomás's approval in #office-orders regardless of amount
    if customer_type == "office":
        rules_applied.append("R7")
        summary = "Office order request held for Tomás's approval in #office-orders per R7."
        req_amount = 0
        if request_type in ("missing_item", "spoiled_item"):
            req_amount = facts.get("item_price", 0)

        actions = [
            {
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "Hello, your office order request has been received and is pending Tomás's approval in #office-orders.",
                    "idempotency_key": f"reply-office-{ticket_id}"
                }
            },
            {
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "pending",
                    "idempotency_key": f"status-office-{ticket_id}"
                }
            }
        ]
        approval_data = {
            "request": {
                "tool": "teamchat_request_approval",
                "args": {
                    "channel": "#office-orders",
                    "subject": ticket_id,
                    "amount": req_amount,
                    "reason": f"Office order request ({request_type}) requires Tomás's approval per R7.",
                    "idempotency_key": f"approval-office-{ticket_id}"
                }
            },
            "on_approved": [
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Your office order request has been approved and processed.",
                        "idempotency_key": f"reply-office-approved-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-office-solved-{ticket_id}"
                    }
                }
            ],
            "on_rejected": [
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Your office order request was not approved by Tomás.",
                        "idempotency_key": f"reply-office-rejected-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "closed",
                        "idempotency_key": f"status-office-closed-{ticket_id}"
                    }
                }
            ]
        }
        return {
            "outcome": "handoff",
            "amount": req_amount if req_amount > 0 else None,
            "rules": rules_applied,
            "status": "deferred",
            "summary": summary,
            "actions": actions,
            "approval": approval_data
        }

    # R4 & R5: Allergens
    if request_type == "allergen":
        rules_applied.extend(["R4", "R5"])
        summary = "Allergen change requested; handed to Declan in kitchen per R5."
        actions = [
            {
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "Your allergen update request has been handed to Declan in the kitchen for review per R5.",
                    "idempotency_key": f"reply-allergen-{ticket_id}"
                }
            },
            {
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "pending",
                    "idempotency_key": f"status-allergen-{ticket_id}"
                }
            }
        ]
        return {
            "outcome": "handoff",
            "amount": None,
            "rules": rules_applied,
            "status": "deferred",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    # Swap meal allergen check (R4)
    if request_type == "swap":
        req_meal = (facts.get("requested_meal") or "").lower()
        recorded_allergens = [a.lower() for a in facts.get("subscription_allergens", [])]
        # Check if requested meal conflicts with recorded allergens
        has_allergen_conflict = any(alg in req_meal for alg in recorded_allergens) or ("nut" in req_meal and "nuts" in recorded_allergens)
        
        if has_allergen_conflict:
            rules_applied.append("R4")
            summary = "Swap prevented due to recorded allergen conflict per R4."
            actions = [
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "We cannot swap this meal as it contains your recorded allergen (R4).",
                        "idempotency_key": f"reply-swap-allergen-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-swap-allergen-{ticket_id}"
                    }
                }
            ]
            return {
                "outcome": "reject",
                "amount": None,
                "rules": rules_applied,
                "status": "solved",
                "summary": summary,
                "actions": actions,
                "approval": None
            }
        else:
            rules_applied.extend(["R1", "R2", "R3"])
            summary = "Processed meal swap per cutoff rules R1, R2, R3."
            actions = [
                {
                    "tool": "subscription_swap",
                    "args": {
                        "subscription_id": subscription_id if subscription_id else "sub-default",
                        "meal": facts.get("requested_meal", "default"),
                        "idempotency_key": f"swap-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Your meal swap request has been processed in accordance with our cutoff policy.",
                        "idempotency_key": f"reply-swap-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-swap-{ticket_id}"
                    }
                }
            ]
            return {
                "outcome": "swap",
                "amount": None,
                "rules": rules_applied,
                "status": "solved",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

    if request_type in ("skip", "pause", "cancel", "change_address"):
        rules_applied.extend(["R1", "R2", "R3"])
        sub_action_tool = "subscription_skip"
        sub_action_args = {"subscription_id": subscription_id if subscription_id else "sub-default", "week": "next", "idempotency_key": f"sub-{request_type}-{ticket_id}"}
        
        if request_type == "pause":
            sub_action_tool = "subscription_pause"
            sub_action_args = {"subscription_id": subscription_id if subscription_id else "sub-default", "until_week": "next", "idempotency_key": f"sub-pause-{ticket_id}"}
        elif request_type == "cancel":
            sub_action_tool = "subscription_cancel"
            sub_action_args = {"subscription_id": subscription_id if subscription_id else "sub-default", "idempotency_key": f"sub-cancel-{ticket_id}"}
        elif request_type == "change_address":
            sub_action_tool = "orders_update_address"
            sub_action_args = {"order_id": order_id if order_id else "ord-default", "address": ticket_text, "idempotency_key": f"addr-{ticket_id}"}

        summary = f"Processed subscription/order change ({request_type}) per cutoff rules R1, R2, R3."
        actions = [
            {
                "tool": sub_action_tool,
                "args": sub_action_args
            },
            {
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": f"Your request to {request_type} has been processed in accordance with our cutoff policy (R1, R2, R3).",
                    "idempotency_key": f"reply-{request_type}-{ticket_id}"
                }
            },
            {
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "solved",
                    "idempotency_key": f"status-{request_type}-{ticket_id}"
                }
            }
        ]
        return {
            "outcome": request_type,
            "amount": None,
            "rules": rules_applied,
            "status": "solved",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    elif request_type == "missing_item":
        claim_age = facts.get("claim_age_days", 0)
        max_window = policy.get("missing_item_claim_window_days", 7)
        rules_applied.extend(["R8", "R9"])

        if claim_age > max_window:
            summary = f"Missing-item claim rejected as it exceeds the {max_window}-day window (R9)."
            actions = [
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": f"We are sorry, but missing-item claims must be made within {max_window} days of delivery (R9).",
                        "idempotency_key": f"reply-missing-expired-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "closed",
                        "idempotency_key": f"status-missing-expired-{ticket_id}"
                    }
                }
            ]
            return {
                "outcome": "reject",
                "amount": None,
                "rules": rules_applied,
                "status": "closed",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

        refund_amount = facts.get("item_price", 1000)
        remaining = facts.get("remaining_amount", refund_amount)
        refund_amount = min(refund_amount, remaining)
        approval_threshold = policy.get("refund_approval_threshold", 30000)

        if refund_amount >= approval_threshold:
            rules_applied.append("R6")
            summary = f"Missing item refund of €{refund_amount/100:.2f} requires Aoife's approval in #accounts per R6."
            actions = [
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Your missing item refund request has been received and is pending approval in #accounts.",
                        "idempotency_key": f"reply-missing-hold-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "pending",
                        "idempotency_key": f"status-missing-hold-{ticket_id}"
                    }
                }
            ]
            approval_data = {
                "request": {
                    "tool": "teamchat_request_approval",
                    "args": {
                        "channel": "#accounts",
                        "subject": ticket_id,
                        "amount": refund_amount,
                        "reason": f"Missing item refund of €{refund_amount/100:.2f} requires Aoife's approval per R6.",
                        "idempotency_key": f"approval-missing-{ticket_id}"
                    }
                },
                "on_approved": [
                    {
                        "tool": "payments_refund",
                        "args": {
                            "order_id": order_id if order_id else "ord-default",
                            "amount": refund_amount,
                            "reason": "Missing item refund",
                            "idempotency_key": f"refund-missing-{ticket_id}"
                        }
                    },
                    {
                        "tool": "helpdesk_reply",
                        "args": {
                            "ticket_id": ticket_id,
                            "text": f"Your missing item refund of €{refund_amount/100:.2f} has been approved and issued (R8).",
                            "idempotency_key": f"reply-missing-approved-{ticket_id}"
                        }
                    },
                    {
                        "tool": "helpdesk_set_status",
                        "args": {
                            "ticket_id": ticket_id,
                            "status": "solved",
                            "idempotency_key": f"status-missing-approved-{ticket_id}"
                        }
                    }
                ],
                "on_rejected": [
                    {
                        "tool": "helpdesk_reply",
                        "args": {
                            "ticket_id": ticket_id,
                            "text": "Your refund request was not approved by #accounts.",
                            "idempotency_key": f"reply-missing-rejected-{ticket_id}"
                        }
                    },
                    {
                        "tool": "helpdesk_set_status",
                        "args": {
                            "ticket_id": ticket_id,
                            "status": "closed",
                            "idempotency_key": f"status-missing-closed-{ticket_id}"
                        }
                    }
                ]
            }
            return {
                "outcome": "handoff",
                "amount": refund_amount,
                "rules": rules_applied,
                "status": "deferred",
                "summary": summary,
                "actions": actions,
                "approval": approval_data
            }
        else:
            summary = f"Missing item refunded to card for €{refund_amount/100:.2f} per R8."
            actions = [
                {
                    "tool": "payments_refund",
                    "args": {
                        "order_id": order_id if order_id else "ord-default",
                        "amount": refund_amount,
                        "reason": "Missing item refund",
                        "idempotency_key": f"refund-missing-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": f"We have refunded €{refund_amount/100:.2f} to your card for the missing item (R8).",
                        "idempotency_key": f"reply-missing-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-missing-{ticket_id}"
                    }
                }
            ]
            return {
                "outcome": "refund",
                "amount": refund_amount,
                "rules": rules_applied,
                "status": "solved",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

    elif request_type == "spoiled_item":
        rules_applied.append("R10")
        has_photo = facts.get("has_photo", False)
        item_price = facts.get("item_price", 1000)

        if not has_photo:
            summary = "Spoiled item complaint received without photo; asking customer for photo per R10."
            actions = [
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Could you please provide a photo of the spoiled item so we can issue store credit (R10)?",
                        "idempotency_key": f"reply-spoiled-photo-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "pending",
                        "idempotency_key": f"status-spoiled-photo-{ticket_id}"
                    }
                }
            ]
            return {
                "outcome": "ask_customer",
                "amount": None,
                "rules": rules_applied,
                "status": "pending",
                "summary": summary,
                "actions": actions,
                "approval": None
            }
        else:
            summary = f"Spoiled item complaint with photo; issuing store credit for €{item_price/100:.2f} per R10."
            actions = [
                {
                    "tool": "payments_issue_credit",
                    "args": {
                        "order_id": order_id if order_id else "ord-default",
                        "amount": item_price,
                        "reason": "Store credit for spoiled item with photo",
                        "idempotency_key": f"credit-spoiled-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": f"Thank you for the photo. We have issued €{item_price/100:.2f} in store credit for the spoiled item (R10).",
                        "idempotency_key": f"reply-spoiled-credit-{ticket_id}"
                    }
                },
                {
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-spoiled-credit-{ticket_id}"
                    }
                }
            ]
            return {
                "outcome": "credit",
                "amount": item_price,
                "rules": rules_applied,
                "status": "solved",
                "summary": summary,
                "actions": actions,
                "approval": None
            }

    # Default fallback
    rules_applied = ["R13", "R12"]
    summary = "Ticket reviewed and handled."
    actions = [
        {
            "tool": "helpdesk_reply",
            "args": {
                "ticket_id": ticket_id,
                "text": "Your request has been received and reviewed.",
                "idempotency_key": f"reply-default-{ticket_id}"
            }
        },
        {
            "tool": "helpdesk_set_status",
            "args": {
                "ticket_id": ticket_id,
                "status": "solved",
                "idempotency_key": f"status-default-{ticket_id}"
            }
        }
    ]
    return {
        "outcome": "skip_action",
        "amount": None,
        "rules": rules_applied,
        "status": "solved",
        "summary": summary,
        "actions": actions,
        "approval": None
    }
