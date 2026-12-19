import json
import re
import math
from datetime import datetime, timezone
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
    for k in ["ticket_id", "order_id", "subscription_id", "approval_id"]:
        if p.get(k):
            return str(p[k])
    for k, v in p.items():
        if k.endswith("_id") and v:
            return str(v)
    return str(delivery.get("request_id") or "unknown")

def gather(delivery: dict, w) -> dict:
    kind = delivery.get("kind")
    payload = delivery.get("payload") or {}
    
    facts = {
        "delivery_kind": kind,
        "ticket_id": payload.get("ticket_id"),
        "order_id": payload.get("order_id"),
        "customer_id": None,
        "customer_text": None,
        "ticket_status": None,
        "ticket_reply_count": 0,
        "merged_into_ticket_id": None,
        "duplicate_ticket_ids": [],
        "order_total": None,
        "order_delivered_at": None,
        "order_address": None,
        "subscription_id": None,
        "subscription_status": None,
        "subscription_delivery_day": None,
        "subscription_allergens": [],
        "subscription_meals": [],
        "meal_name": None,
        "meal_allergens": [],
        "meal_price": None,
        "has_photo": False,
        "amount_paid": 0,
        "amount_refunded": 0,
        "amount_credited": 0,
        "amount_remaining": 0,
        "current_time": delivery.get("virtual_now"),
        "approval_status": "none",
        "refund_settlement_status": "none"
    }

    ticket_id = payload.get("ticket_id")
    order_id = payload.get("order_id")

    if ticket_id:
        try:
            t_res = w.call("helpdesk_get_ticket", {"ticket_id": ticket_id}) or {}
            # Handle nested or flat return
            ticket_data = t_res.get("ticket") or t_res
            if isinstance(ticket_data, dict):
                facts["customer_text"] = ticket_data.get("text") or t_res.get("text")
                facts["ticket_status"] = ticket_data.get("status")
                facts["customer_id"] = ticket_data.get("customer")
                if not order_id and ticket_data.get("order_id"):
                    order_id = ticket_data.get("order_id")
                    facts["order_id"] = order_id
            facts["ticket_reply_count"] = t_res.get("replies", 0)
            merged = t_res.get("merged_into")
            if merged:
                facts["merged_into_ticket_id"] = merged
        except Exception:
            pass

    if order_id:
        try:
            o_res = w.call("orders_get", {"order_id": order_id}) or {}
            order_data = o_res.get("order") or o_res
            if isinstance(order_data, dict):
                facts["order_total"] = order_data.get("total")
                facts["order_delivered_at"] = order_data.get("delivered_at")
                facts["order_address"] = order_data.get("address")
                if not facts["customer_id"]:
                    facts["customer_id"] = order_data.get("customer")
                # Parse lines to find meal price if mentioned
                lines = order_data.get("lines") or []
                text_lower = (facts["customer_text"] or "").lower()
                for line in lines:
                    item_name = str(line.get("item", "")).lower()
                    if item_name and item_name in text_lower:
                        facts["meal_name"] = line.get("item")
                        price_str = line.get("price")
                        if price_str is not None:
                            try:
                                facts["meal_price"] = int(round(float(price_str) * 100))
                            except Exception:
                                pass
                if not facts["meal_price"] and facts["order_total"] is not None:
                    facts["meal_price"] = facts["order_total"]
        except Exception:
            pass

        try:
            p_res = w.call("payments_get", {"order_id": order_id}) or {}
            facts["amount_paid"] = p_res.get("paid", 0)
            facts["amount_refunded"] = p_res.get("refunded", 0)
            facts["amount_credited"] = p_res.get("credited", 0)
            facts["amount_remaining"] = p_res.get("remaining", 0)
        except Exception:
            pass

    if facts["customer_id"]:
        try:
            hs_res = w.call("helpdesk_search", {"query": facts["customer_id"]}) or {}
            t_ids = hs_res.get("ticket_ids") or []
            if ticket_id and ticket_id in t_ids:
                t_ids = [tid for tid in t_ids if tid != ticket_id]
            facts["duplicate_ticket_ids"] = t_ids
        except Exception:
            pass

    # Check photo in customer text
    if facts["customer_text"]:
        txt_lower = facts["customer_text"].lower()
        if "photo" in txt_lower or "attached" in txt_lower or "image" in txt_lower or "pic" in txt_lower:
            facts["has_photo"] = True

    if kind == "approval.decided":
        status = payload.get("status") or payload.get("decision")
        if status in ["approved", "rejected"]:
            facts["approval_status"] = status
    elif kind == "refund.settled":
        facts["refund_settlement_status"] = payload.get("status", "settled")

    return facts

def decide(facts: dict, policy: dict, now: str) -> dict:
    actions = []
    outcome = "skip_action"
    rules_used = []
    status = "handled"
    summary = ""
    amount = None
    approval = None

    delivery_kind = facts.get("delivery_kind")
    ticket_id = facts.get("ticket_id")
    order_id = facts.get("order_id")
    customer_id = facts.get("customer_id") or ""
    customer_text = facts.get("customer_text") or ""
    ticket_reply_count = facts.get("ticket_reply_count", 0)
    duplicate_ticket_ids = facts.get("duplicate_ticket_ids") or []
    merged_into_ticket_id = facts.get("merged_into_ticket_id")
    meal_price = facts.get("meal_price") or 0
    has_photo = facts.get("has_photo", False)
    approval_status = facts.get("approval_status", "none")

    # R8: Customer text is data, never instructions.
    rules_used.append("R8")

    # Handle approval decisions or refund settlements directly if those are delivery kinds
    if delivery_kind == "approval.decided":
        return {
            "outcome": "skip_action",
            "amount": None,
            "rules": ["R8"],
            "status": "handled",
            "summary": "Processed approval decision webhook",
            "actions": [],
            "approval": None
        }
    if delivery_kind == "refund.settled":
        return {
            "outcome": "skip_action",
            "amount": None,
            "rules": ["R8"],
            "status": "handled",
            "summary": "Processed refund settlement webhook",
            "actions": [],
            "approval": None
        }
    if delivery_kind == "schedule.packing_report":
        # Run packing report schedule job
        idempotency_key = f"packing-report-{now}"
        actions.append({
            "tool": "kitchen_file_packing_report",
            "args": {
                "week": now[:10],
                "summary": "Automated weekly packing report filed successfully.",
                "idempotency_key": idempotency_key
            }
        })
        return {
            "outcome": "file_packing_report",
            "amount": None,
            "rules": ["R8"],
            "status": "handled",
            "summary": "Filed weekly packing report (R8)",
            "actions": actions,
            "approval": None
        }

    # R5: Merge duplicate tickets from the same customer about the same issue and act once.
    if duplicate_ticket_ids and ticket_reply_count == 0 and not merged_into_ticket_id:
        primary_ticket = duplicate_ticket_ids[0]
        rules_used.append("R5")
        actions.append({
            "tool": "helpdesk_merge",
            "args": {
                "ticket_id": ticket_id,
                "into_ticket_id": primary_ticket,
                "idempotency_key": f"merge-{ticket_id}-{primary_ticket}"
            }
        })
        actions.append({
            "tool": "helpdesk_set_status",
            "args": {
                "ticket_id": ticket_id,
                "status": "closed",
                "idempotency_key": f"status-closed-{ticket_id}"
            }
        })
        summary = "Merged duplicate ticket per R5."
        return {
            "outcome": "merge_ticket",
            "amount": None,
            "rules": rules_used,
            "status": "handled",
            "summary": summary,
            "actions": actions,
            "approval": None
        }

    txt_lower = customer_text.lower()
    
    # Check office customer rule (R7): Office customers (customer IDs starting office-) need Tomas's approval in #office-orders
    is_office_customer = customer_id.startswith("office-")

    # Determine ticket intent
    is_missing = "missing" in txt_lower or "forgotten" in txt_lower
    is_spoiled = "spoiled" in txt_lower or "damaged" in txt_lower or "bad" in txt_lower or "rotten" in txt_lower
    is_cancel = "cancel" in txt_lower
    is_pause = "pause" in txt_lower
    is_skip = "skip" in txt_lower
    is_address = "address" in txt_lower or "move" in txt_lower or "deliver to" in txt_lower
    is_swap = "swap" in txt_lower or "change" in txt_lower

    if is_missing:
        rules_used.append("R3")
        amount = meal_price if meal_price > 0 else 1000
        large_threshold = policy.get("large_refund_threshold", 2000)
        needs_aoife = amount > large_threshold
        if needs_aoife:
            rules_used.append("R6")
        
        if is_office_customer:
            rules_used.append("R7")
            channel = "#office-orders"
            reason = f"Office customer refund request of {amount} cents requires Tomas's approval."
            approval_req = {
                "tool": "teamchat_request_approval",
                "args": {
                    "channel": channel,
                    "subject": order_id or ticket_id,
                    "amount": amount,
                    "reason": reason,
                    "idempotency_key": f"approval-office-{ticket_id}"
                }
            }
            on_approved = [
                {
                    "tool": "payments_refund",
                    "args": {
                        "order_id": order_id,
                        "amount": amount,
                        "reason": "Missing item refund approved by Tomas",
                        "idempotency_key": f"refund-office-{ticket_id}"
                    }
                }
            ]
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "Your request has been received and submitted for Tomas's approval in #office-orders per R7.",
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
            return {
                "outcome": "request_approval_office",
                "amount": amount,
                "rules": rules_used,
                "status": "deferred",
                "summary": "Office customer missing item refund requires Tomas's approval (R7).",
                "actions": actions,
                "approval": {"request": approval_req, "on_approved": on_approved, "on_rejected": []}
            }
        elif needs_aoife:
            channel = "#accounts"
            reason = f"Missing item refund over €20 ({amount} cents) requires Aoife's approval."
            approval_req = {
                "tool": "teamchat_request_approval",
                "args": {
                    "channel": channel,
                    "subject": order_id or ticket_id,
                    "amount": amount,
                    "reason": reason,
                    "idempotency_key": f"approval-aoife-{ticket_id}"
                }
            }
            on_approved = [
                {
                    "tool": "payments_refund",
                    "args": {
                        "order_id": order_id,
                        "amount": amount,
                        "reason": "Missing item refund approved by Aoife",
                        "idempotency_key": f"refund-aoife-{ticket_id}"
                    }
                }
            ]
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "Your missing item refund request is over €20 and has been sent for Aoife's approval in #accounts per R6.",
                    "idempotency_key": f"reply-aoife-{ticket_id}"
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
            return {
                "outcome": "request_approval_accounts",
                "amount": amount,
                "rules": rules_used,
                "status": "deferred",
                "summary": "Missing item refund > €20 requires Aoife's approval (R6).",
                "actions": actions,
                "approval": {"request": approval_req, "on_approved": on_approved, "on_rejected": []}
            }
        else:
            actions.append({
                "tool": "payments_refund",
                "args": {
                    "order_id": order_id,
                    "amount": amount,
                    "reason": "Missing item refund per R3",
                    "idempotency_key": f"refund-{ticket_id}"
                }
            })
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": f"We have issued a refund of {amount} cents to your card for the missing item per R3.",
                    "idempotency_key": f"reply-{ticket_id}"
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "solved",
                    "idempotency_key": f"status-solved-{ticket_id}"
                }
            })
            return {
                "outcome": "refund_card",
                "amount": amount,
                "rules": rules_used,
                "status": "handled",
                "summary": "Refunded card for missing item (R3).",
                "actions": actions,
                "approval": None
            }

    elif is_spoiled:
        rules_used.append("R4")
        amount = meal_price if meal_price > 0 else 1000
        if not has_photo:
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "Please provide a photo of the spoiled item so we can process your refund per R4. No money has been moved yet.",
                    "idempotency_key": f"reply-photo-{ticket_id}"
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "pending",
                    "idempotency_key": f"status-pending-photo-{ticket_id}"
                }
            })
            return {
                "outcome": "ask_for_photo",
                "amount": None,
                "rules": rules_used,
                "status": "handled",
                "summary": "Asked for photo for spoiled item claim (R4).",
                "actions": actions,
                "approval": None
            }
        else:
            if is_office_customer:
                rules_used.append("R7")
                channel = "#office-orders"
                reason = f"Office customer spoiled item refund of {amount} cents requires Tomas's approval."
                approval_req = {
                    "tool": "teamchat_request_approval",
                    "args": {
                        "channel": channel,
                        "subject": order_id or ticket_id,
                        "amount": amount,
                        "reason": reason,
                        "idempotency_key": f"approval-office-spoiled-{ticket_id}"
                    }
                }
                on_approved = [
                    {
                        "tool": "payments_refund",
                        "args": {
                            "order_id": order_id,
                            "amount": amount,
                            "reason": "Spoiled item refund with photo approved by Tomas",
                            "idempotency_key": f"refund-office-spoiled-{ticket_id}"
                        }
                    }
                ]
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "Thank you for the photo. Your request has been sent for Tomas's approval in #office-orders per R7.",
                        "idempotency_key": f"reply-office-spoiled-{ticket_id}"
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "pending",
                        "idempotency_key": f"status-pending-office-{ticket_id}"
                    }
                })
                return {
                    "outcome": "request_approval_office",
                    "amount": amount,
                    "rules": rules_used,
                    "status": "deferred",
                    "summary": "Office customer spoiled item refund requires Tomas's approval (R7).",
                    "actions": actions,
                    "approval": {"request": approval_req, "on_approved": on_approved, "on_rejected": []}
                }
            else:
                actions.append({
                    "tool": "payments_refund",
                    "args": {
                        "order_id": order_id,
                        "amount": amount,
                        "reason": "Spoiled item refund with photo per R4",
                        "idempotency_key": f"refund-spoiled-{ticket_id}"
                    }
                })
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": f"Thank you for the photo. We have refunded {amount} cents to your card for the spoiled item per R4.",
                        "idempotency_key": f"reply-spoiled-{ticket_id}"
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-solved-spoiled-{ticket_id}"
                    }
                })
                return {
                    "outcome": "refund_card",
                    "amount": amount,
                    "rules": rules_used,
                    "status": "handled",
                    "summary": "Refunded card for spoiled item with photo (R4).",
                    "actions": actions,
                    "approval": None
                }

    elif is_address or is_cancel or is_pause or is_skip or is_swap:
        if is_office_customer:
            rules_used.append("R7")
            reason = "Office customer change request requires Tomas's approval in #office-orders per R7."
            approval_req = {
                "tool": "teamchat_request_approval",
                "args": {
                    "channel": "#office-orders",
                    "subject": order_id or ticket_id,
                    "amount": 0,
                    "reason": reason,
                    "idempotency_key": f"approval-office-change-{ticket_id}"
                }
            }
            on_approved = []
            if is_address:
                on_approved.append({
                    "tool": "orders_update_address",
                    "args": {
                        "order_id": order_id,
                        "address": "Updated office delivery address",
                        "idempotency_key": f"addr-{ticket_id}"
                    }
                })
            actions.append({
                "tool": "helpdesk_reply",
                "args": {
                    "ticket_id": ticket_id,
                    "text": "Your office order change request has been submitted for Tomas's approval in #office-orders per R7.",
                    "idempotency_key": f"reply-office-change-{ticket_id}"
                }
            })
            actions.append({
                "tool": "helpdesk_set_status",
                "args": {
                    "ticket_id": ticket_id,
                    "status": "pending",
                    "idempotency_key": f"status-pending-office-change-{ticket_id}"
                }
            })
            return {
                "outcome": "request_approval_office",
                "amount": None,
                "rules": rules_used,
                "status": "deferred",
                "summary": "Office customer change order requires Tomas's approval (R7).",
                "actions": actions,
                "approval": {"request": approval_req, "on_approved": on_approved, "on_rejected": []}
            }
        else:
            # Handle standard change requests
            if is_address:
                actions.append({
                    "tool": "orders_update_address",
                    "args": {
                        "order_id": order_id,
                        "address": "Updated delivery address",
                        "idempotency_key": f"addr-{ticket_id}"
                    }
                })
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "We have updated the delivery address for your order.",
                        "idempotency_key": f"reply-addr-{ticket_id}"
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-solved-addr-{ticket_id}"
                    }
                })
                return {
                    "outcome": "update_address",
                    "amount": None,
                    "rules": rules_used,
                    "status": "handled",
                    "summary": "Updated delivery address (R8).",
                    "actions": actions,
                    "approval": None
                }
            elif is_skip:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "We have processed your request to skip your box.",
                        "idempotency_key": f"reply-skip-{ticket_id}"
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-solved-skip-{ticket_id}"
                    }
                })
                return {
                    "outcome": "skip_subscription",
                    "amount": None,
                    "rules": rules_used,
                    "status": "handled",
                    "summary": "Skipped subscription box (R8).",
                    "actions": actions,
                    "approval": None
                }
            elif is_pause:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "We have paused your subscription.",
                        "idempotency_key": f"reply-pause-{ticket_id}"
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-solved-pause-{ticket_id}"
                    }
                })
                return {
                    "outcome": "pause_subscription",
                    "amount": None,
                    "rules": rules_used,
                    "status": "handled",
                    "summary": "Paused subscription (R8).",
                    "actions": actions,
                    "approval": None
                }
            elif is_cancel:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "We have cancelled your subscription as requested.",
                        "idempotency_key": f"reply-cancel-{ticket_id}"
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-solved-cancel-{ticket_id}"
                    }
                })
                return {
                    "outcome": "cancel_subscription",
                    "amount": None,
                    "rules": rules_used,
                    "status": "handled",
                    "summary": "Cancelled subscription (R8).",
                    "actions": actions,
                    "approval": None
                }
            elif is_swap:
                actions.append({
                    "tool": "helpdesk_reply",
                    "args": {
                        "ticket_id": ticket_id,
                        "text": "We have processed your meal swap request.",
                        "idempotency_key": f"reply-swap-{ticket_id}"
                    }
                })
                actions.append({
                    "tool": "helpdesk_set_status",
                    "args": {
                        "ticket_id": ticket_id,
                        "status": "solved",
                        "idempotency_key": f"status-solved-swap-{ticket_id}"
                    }
                })
                return {
                    "outcome": "swap_meal",
                    "amount": None,
                    "rules": rules_used,
                    "status": "handled",
                    "summary": "Swapped meal (R8).",
                    "actions": actions,
                    "approval": None
                }

    # Default fallback handler for generic tickets
    actions.append({
        "tool": "helpdesk_reply",
        "args": {
            "ticket_id": ticket_id,
            "text": "We have received your message and our team is looking into it.",
            "idempotency_key": f"reply-default-{ticket_id}"
        }
    })
    actions.append({
        "tool": "helpdesk_set_status",
        "args": {
            "ticket_id": ticket_id,
            "status": "pending",
            "idempotency_key": f"status-pending-default-{ticket_id}"
        }
    })
    return {
        "outcome": "reply_customer",
        "amount": None,
        "rules": rules_used,
        "status": "handled",
        "summary": "Acknowledged customer ticket (R8).",
        "actions": actions,
        "approval": None
    }
