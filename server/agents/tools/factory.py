"""Create tools without changing their configured JSON Schema contract."""
import hashlib
import json
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from jsonschema.validators import validator_for
from referencing import Registry
from langchain_core.tools import StructuredTool
from agents.tools.external import execute_external_api
from agents.location import upgrade_location_schema
from agents.support import SUPPORT_CONTEXT
from agents.booking import BOOKING_CONTEXT


# Only these built-in endpoint/name pairs use the owning agent's business context.
BUSINESS_TOOL_ENDPOINTS = {
    'check_availability': '/bookings/api/availability',
    'bookAppointment': '/bookings/api/create-booking',
    'prepare_booking_quote': '/bookings/api/prepare-booking-quote',
    'reschedule_booking': '/bookings/api/reschedule-booking',
    'cancel_booking': '/bookings/api/cancel-booking',
    'get_booking_info': '/bookings/api/get-booking',
    'request_human_touch': '/bookings/api/request-human-touch',
    'lookup_customer_context': '/bookings/api/lookup-context',
    'get_job_info': '/bookings/api/get-job',
    'get_quote_info': '/bookings/api/get-quote',
    'create_ticket': '/bookings/api/create-ticket',
    'get_service_location_options': '/bookings/api/service-location-options',
}


class ToolFactory:
    @staticmethod
    def create_external_tool(tool_config: Any, operation_scope=None, client_timezone=None,
                             business_id=None) -> StructuredTool:
        name = tool_config.name
        schema = deepcopy(tool_config.json_schema or {'type': 'object', 'properties': {}})
        endpoint = urlsplit(tool_config.url or '').path.rstrip('/')
        if name in ('bookAppointment', 'prepare_booking_quote') and endpoint in ('/bookings/api/create-booking', '/bookings/api/prepare-booking-quote'):
            schema = upgrade_location_schema(schema)
        elif name == 'check_availability' and endpoint == '/bookings/api/availability':
            fields = schema.setdefault('properties', {})
            fields.update({key: value for key, value in upgrade_location_schema({})['properties'].items()
                           if key in ('timezone', 'location_type', 'business_location_id', 'client_location', 'service_address')})
            fields.pop('customer_address', None)
        if schema.get('type', 'object') != 'object':
            raise ValueError('Tool input schema must describe an object.')
        bound_business_id = None
        if BUSINESS_TOOL_ENDPOINTS.get(name) == endpoint and business_id is not None:
            bound_business_id = str(business_id).strip()
            if not bound_business_id:
                raise ValueError('Built-in tools require the owning agent business ID.')
            # Saved schemas may predate runtime binding. The database context is
            # authoritative even if a schema contains an obsolete enum or default.
            schema.setdefault('properties', {})['business_id'] = {'type': 'string'}
        is_support_tool = BUSINESS_TOOL_ENDPOINTS.get(name) == endpoint and name in (
            'create_ticket', 'lookup_customer_context', 'request_human_touch')
        is_ticket = is_support_tool and name == 'create_ticket'
        if is_support_tool:
            schema.setdefault('properties', {})['chat_id'] = {'type': 'string'}
        if is_ticket:
            schema['properties']['new_issue'] = {'type': 'boolean', 'description':
                'True ONLY for a distinctly different customer problem with consent to a separate ticket. '
                'Omit for the same issue, retries, additional details, corrections, or acknowledgments.'}
        model_schema = deepcopy(schema)
        if is_support_tool:
            model_schema['properties'].pop('chat_id', None)
            model_schema['required'] = [field for field in model_schema.get('required', []) if field != 'chat_id']
        if bound_business_id is not None:
            model_schema['properties'].pop('business_id', None)
            model_schema['required'] = [field for field in model_schema.get('required', [])
                                        if field != 'business_id']
        # An empty registry rejects remote references instead of fetching arbitrary URLs.
        validator_class = validator_for(schema)
        validator_class.check_schema(schema)
        validator = validator_class(schema, registry=Registry())
        scope = operation_scope or uuid4().hex
        is_booking = (name == 'bookAppointment' and
                      urlsplit(tool_config.url or '').path.rstrip('/') == '/bookings/api/create-booking')

        timed_booking_tool = endpoint in (
            '/bookings/api/create-booking', '/bookings/api/prepare-booking-quote', '/bookings/api/availability', '/bookings/api/reschedule-booking')
        if client_timezone:
            from zoneinfo import ZoneInfo
            ZoneInfo(client_timezone)  # Reject malformed session metadata before creating tools.

        if is_booking and bound_business_id is not None:
            model_schema = {'type': 'object', 'properties': {}, 'additionalProperties': False}

        async def tool_wrapper(**kwargs) -> str:
            booking_state = BOOKING_CONTEXT.get()
            if is_booking and bound_business_id is not None:
                if booking_state and booking_state.get('booked'):
                    return json.dumps(booking_state['booked'])
                if (not booking_state or not booking_state.get('quote') or not booking_state.get('confirmed')
                        or booking_state.get('quote_prepared_this_turn')):
                    return json.dumps({'status': 'error', 'code': 'confirmation_required',
                        'message': 'Prepare a quote, show its complete confirmation text, and wait for a new customer message approving it.',
                        'retryable': False})
                token = booking_state['quote']['confirmation_token']
                result = await execute_external_api(url=tool_config.url, method='POST',
                    timeout=tool_config.timeout_seconds or 30,
                    payload={'business_id': bound_business_id, 'agent_booking': True, 'confirmation_token': token},
                    idempotency_key='agent-quote:' + hashlib.sha256(token.encode()).hexdigest())
                try:
                    body = json.loads(result)
                    if body.get('status') == 'success' and body.get('booking_id'):
                        booking_state['booked'] = body
                except (ValueError, TypeError):
                    pass
                return result
            context = SUPPORT_CONTEXT.get() if is_support_tool else None
            if is_ticket and context and context.get('acknowledgment'):
                return json.dumps({'status': 'error', 'code': 'no_new_issue',
                    'message': 'The customer is acknowledging the previous reply. Reply briefly without creating another ticket.',
                    'retryable': False})
            if is_support_tool:
                kwargs.pop('chat_id', None)
                if context:
                    kwargs['chat_id'] = context['chat_id']
            if bound_business_id is not None:
                # Apply before validation and retry-key generation. Never let a
                # model-supplied ID select a different business or cause a 401.
                kwargs['business_id'] = bound_business_id
            if client_timezone and timed_booking_tool:
                kwargs['timezone'] = client_timezone
            errors = {}
            for error in validator.iter_errors(kwargs):
                path = '.'.join(str(part) for part in error.absolute_path) or 'arguments'
                # Do not echo argument values (which can contain personal information).
                if error.validator == 'required' and isinstance(error.instance, dict):
                    for field in error.validator_value:
                        if field not in error.instance:
                            field_path = f'{path}.{field}' if path != 'arguments' else field
                            errors[field_path] = ['This field is required.']
                else:
                    errors.setdefault(path, []).append(f'Invalid value for the configured {error.validator} constraint.')
            if errors:
                return json.dumps({'status': 'error', 'code': 'invalid_request',
                    'message': 'Correct the identified fields before trying again.', 'errors': errors,
                    'retryable': False})
            key = None
            if is_ticket:
                new_issue = kwargs.pop('new_issue', False)
                if context:
                    key = context.get('turn_ticket_key') or (
                        context['new_issue_key'] if new_issue else context['ticket_request_key'])
                    context['turn_ticket_key'] = key
                elif operation_scope:
                    identity = [scope, 'support-ticket', kwargs.get('subject', '').strip().casefold() if new_issue else 'primary']
                    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            if is_booking:
                # Stable across model retries, including changes to notes or optional fields.
                identity = {field: str(kwargs.get(field) or '').strip()
                            for field in ('business_id', 'service_id', 'booking_date', 'start_time', 'client_email')}
                identity['start_time'] = identity['start_time'][:5]
                identity['client_email'] = identity['client_email'].lower()
                key = hashlib.sha256(json.dumps([scope, identity], sort_keys=True).encode()).hexdigest()
            response = await execute_external_api(
                url=tool_config.url, method=tool_config.method or 'POST',
                timeout=tool_config.timeout_seconds or 5, payload=kwargs,
                idempotency_key=key,
            )
            if is_ticket and context:
                try:
                    result = json.loads(response)
                    if result.get('status') == 'success' and (result.get('ticket') or {}).get('id'):
                        context['ticket_request_key'] = result.get('request_key') or key
                except (ValueError, TypeError, AttributeError):
                    pass
            if name == 'prepare_booking_quote' and BUSINESS_TOOL_ENDPOINTS.get(name) == endpoint:
                try:
                    body = json.loads(response)
                    if body.get('status') == 'success' and body.get('confirmation_token') and booking_state is not None:
                        booking_state.update(quote=body, booked=None, confirmed=False, quote_prepared_this_turn=True,
                                             prepared_at_turn=booking_state.get('user_turn'),
                                             prepared_after_index=booking_state.get('transcript_length', 0) - 1)
                except (ValueError, TypeError):
                    pass
            return response

        return StructuredTool.from_function(
            name=name, description=tool_config.description,
            coroutine=tool_wrapper, args_schema=model_schema,
        )
