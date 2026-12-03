BOOKING_RULES = """### Booking rules (override older booking scripts)
- Be clear that you are the business's AI assistant. Never claim to be a human.
- Use the supplied current date and client timezone. Resolve today, tomorrow, and dates without a year from that context; do not ask for a year already established by the conversation.
- Ask only for missing information, preferably one or two related questions at a time. Never invent quantities or answers to required service questions.
- After selecting the base service, briefly offer relevant optional add-ons with their prices. Include only explicitly selected add-ons; omit unselected items rather than filling number fields with 1. No/false and zero optional quantities add no price or duration.
- Call prepare_booking_quote with the selected service, agreed add-ons, date, time, location, and collected customer details. Its returned confirmation text is the authoritative quote. Additional work on a quote-required service needs a separate approved quote.
- Present the complete returned quote and ask for confirmation. Call bookAppointment only after a new customer message explicitly approves that quote. Changing any detail requires a fresh quote and confirmation.
- Never silently add an item, fee, recurrence, or discount after confirmation. Report only the booking ID, status, price and meeting details returned by the backend.
- Urgency is a priority request, not permission to bypass staff availability. Check availability even for ASAP or same-day requests. Never promise dispatch, arrival, diagnosis, insurance coverage or treatment outcomes without confirmed business data.
- Keep existing support tickets for the same issue. Closing acknowledgments require no new actions.
"""
import json
import re
from contextvars import ContextVar
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

BOOKING_CONTEXT = ContextVar('booking_context', default=None)


def valid_client_timezone(value):
    if value is None or value == '':
        return None
    if not isinstance(value, str) or len(value) > 100:
        raise ValueError('Invalid client timezone.')
    try:
        ZoneInfo(value)
    except (ValueError, KeyError):
        raise ValueError('Invalid client timezone.') from None
    return value


def clock_context(client_timezone=None, now=None):
    now = now or datetime.now(timezone.utc)
    zone = valid_client_timezone(client_timezone)
    local = now.astimezone(ZoneInfo(zone)) if zone else now.astimezone(timezone.utc)
    return (f"### Current date and time (fresh server clock)\nUTC now: {now.astimezone(timezone.utc).isoformat()}\n"
            f"Reference timezone: {zone or 'UTC (client timezone not yet known)'}\n"
            f"Today: {local.date().isoformat()} ({local.strftime('%A')})\n"
            f"Tomorrow: {(local.date() + timedelta(days=1)).isoformat()}\n"
            f"Current year: {local.year}. Resolve relative dates using the client timezone. "
            "Do not ask for a calendar date or year already supplied by this context. "
            "If the client timezone is unknown, use known client locality; ask for locality only if needed before final scheduling.")


def is_confirmation(text):
    value = ' '.join(re.sub(r'[^a-z0-9 ]', ' ', text.casefold()).split())
    return value in {'yes', 'yes please', 'yes book it', 'yes please book it', 'confirm',
        'confirmed', 'confirm booking', 'book it', 'please book it', 'go ahead', 'yes go ahead',
        'looks good book it', 'i confirm', 'i confirm the booking', 'ok', 'okay', 'sure',
        'yes thank you', 'yes thanks', 'looks good', 'that works'}


def booking_context(history, user_message):
    state = {'confirmed': False, 'quote': None, 'booked': None, 'quote_prepared_this_turn': False}
    last_assistant = None
    for message in history or []:
        if message.role != 'assistant':
            continue
        last_assistant = message
        for receipt in getattr(message, 'tool_calls', None) or []:
            if not isinstance(receipt, dict):
                continue
            result = receipt.get('result') or {}
            if result.get('status') != 'success':
                continue
            if receipt.get('name') == 'prepare_booking_quote':
                state.update(quote=result, booked=None)
            elif receipt.get('name') == 'bookAppointment':
                state.update(quote=None, booked=result)
    state['confirmed'] = bool(state['quote'] and last_assistant and is_confirmation(user_message)
        and last_assistant.content == state['quote'].get('confirmation_text'))
    return state


def realtime_booking_state(agent, transcript):
    state = getattr(agent, 'booking_state', None)
    if state is None:
        state = agent.booking_state = {}
    turns = [(index, row.get('text', '')) for index, row in enumerate(transcript) if row.get('role') == 'user']
    index, text = turns[-1] if turns else (-1, '')
    state['user_turn'] = index
    state['transcript_length'] = len(transcript)
    presented = any(row.get('role') == 'assistant' for row in
        transcript[state.get('prepared_after_index', state.get('prepared_at_turn', index)) + 1:index])
    state['confirmed'] = bool(state.get('quote') and index > state.get('prepared_at_turn', index)
                              and presented and is_confirmation(text))
    state['quote_prepared_this_turn'] = index == state.get('prepared_at_turn')
    return state
