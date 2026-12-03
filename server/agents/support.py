SUPPORT_RULES = """### Support ticket continuity
These rules take precedence over generic support workflow instructions.
- Respond to the customer's latest message, using the conversation history and successful tool results.
- For a booking-form problem, ask what happens and offer practical help before escalation. Offer a ticket when staff attention is needed; create it only when the customer agrees or explicitly asks for a ticket.
- Create one ticket per issue. After a successful create_ticket response, retain its ticket ID and refer to that same ticket for follow-ups, corrections, and status questions.
- Acknowledgments such as 'OK', 'thank you', and 'got it' require a brief closing reply. Do not look up records, create a ticket, or repeat an escalation for an acknowledgment.
- An empty customer lookup does not invalidate a ticket already confirmed by a successful tool result. Never create a replacement just because a lookup did not find it.
- Set new_issue=true only when the customer describes a distinctly different problem and agrees to a separate ticket. Extra details, repeated complaints, and acknowledgments are the same issue.
- Quote ticket IDs only from successful tool results. Never invent, replace, or 'correct' a ticket number without verified information.
- Confirm ticket creation only. Do not claim that staff received an email or an instant notification unless the tool explicitly confirms delivery.
"""

import json
import re
from contextvars import ContextVar
from uuid import uuid4

SUPPORT_CONTEXT = ContextVar('support_context', default=None)


def is_acknowledgment(text):
    normalized = ' '.join(re.sub(r'[^a-z0-9 ]', ' ', text.casefold()).split())
    return normalized in {
        'ok', 'okay', 'got it', 'understood', 'alright', 'thanks', 'thank you',
        'thank you so much', 'thanks a lot', 'ok thank you', 'okay thank you',
        'ok thanks', 'okay thanks', 'great thanks', 'great thank you',
        'thanks for your help', 'thank you for your help',
    }


def ticket_receipts(message):
    for receipt in getattr(message, 'tool_calls', None) or []:
        if not isinstance(receipt, dict) or receipt.get('name') not in ('create_ticket', 'prepare_booking_quote', 'bookAppointment'):
            continue
        result = receipt.get('result')
        if isinstance(result, dict) and result.get('status') == 'success' and ((result.get('ticket') or {}).get('id') or result.get('confirmation_token') or result.get('booking_id')):
            yield receipt


def last_reply_confirmed_ticket(history):
    for message in reversed(history or []):
        if message.role == 'assistant':
            return any(receipt['name'] in ('create_ticket', 'bookAppointment') for receipt in ticket_receipts(message)) or bool(re.search(
                r'(?i)(?:ticket|booking reference)\s*[#*:\s]*(?:[0-9]{4,})', message.content or ''))
    return False


def conversation_context(chat_id, history, user_message, message_id=None):
    key = f'chat-ticket:{chat_id}'
    for message in reversed(history or []):
        receipts = [receipt for receipt in ticket_receipts(message) if receipt['name'] == 'create_ticket']
        if receipts:
            key = receipts[-1]['result'].get('request_key') or key
            break
    return {'chat_id': str(chat_id), 'ticket_request_key': key,
            'new_issue_key': f'chat-ticket:{chat_id}:message:{message_id or uuid4().hex}',
            'acknowledgment': is_acknowledgment(user_message)}


def collect_ticket_receipts(messages):
    calls = {}
    receipts = []
    for message in messages:
        for call in getattr(message, 'tool_calls', None) or []:
            if isinstance(call, dict) and call.get('name') in ('create_ticket', 'prepare_booking_quote', 'bookAppointment'):
                calls[call['id']] = call
        call = calls.get(getattr(message, 'tool_call_id', None))
        if not call:
            continue
        try:
            result = json.loads(message.content)
        except (ValueError, TypeError):
            continue
        if isinstance(result, dict) and result.get('status') == 'success' and ((result.get('ticket') or {}).get('id') or result.get('confirmation_token') or result.get('booking_id')):
            receipts.append({'id': call['id'], 'name': call['name'],
                             'args': call['args'], 'result': result})
    return receipts
