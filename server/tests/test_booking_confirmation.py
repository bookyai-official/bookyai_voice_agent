import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from langchain_core.messages import AIMessage, ToolMessage, SystemMessage
from agents.base import BaseAgent
from agents.booking import BOOKING_CONTEXT, booking_context, clock_context, valid_client_timezone, realtime_booking_state
from agents.tools import get_tools
from agents.tools.factory import ToolFactory
from services.agent_context import live_agent_context
from tests.test_tool_business_context import config


def quote():
    return {'status': 'success', 'confirmation_token': 'signed-canonical-quote',
            'confirmation_text': 'Service: Deep clean. Windows: 1 ($8). Total: $233.00. Shall I book these exact details?'}


def confirmed_history(content=None):
    return [SimpleNamespace(role='assistant', content=content or quote()['confirmation_text'],
        tool_calls=[{'id': 'q1', 'name': 'prepare_booking_quote', 'args': {}, 'result': quote()}])]


class BookingConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_clock_uses_client_day_and_computes_tomorrow_including_year_rollover(self):
        now = datetime(2026, 12, 3, 21, 30, tzinfo=timezone.utc)
        local = clock_context('Asia/Karachi', now)
        self.assertIn('Today: 2026-12-04', local)
        self.assertIn('Tomorrow: 2026-12-05', local)
        self.assertIn('Current year: 2026', local)
        rollover = clock_context('Asia/Karachi', datetime(2026, 12, 31, 21, tzinfo=timezone.utc))
        self.assertIn('Today: 2027-01-01', rollover)
        self.assertIn('Tomorrow: 2027-01-02', rollover)
        west = clock_context('America/Los_Angeles', datetime(2027, 1, 1, 1, tzinfo=timezone.utc))
        self.assertIn('Today: 2026-12-31', west)
        self.assertIn('Tomorrow: 2027-01-01', west)

    async def test_bad_timezone_metadata_is_rejected(self):
        for value in ('Fake/Zone', '../etc/passwd', [], 42):
            with self.subTest(value=value), self.assertRaises(ValueError):
                valid_client_timezone(value)

    async def test_only_a_new_approval_of_the_exact_displayed_quote_can_finalize(self):
        for answer in ('Yes', 'OK', 'sure'):
            self.assertTrue(booking_context(confirmed_history(), answer)['confirmed'])
        for text in ('Yes but remove the windows', 'No', 'Tomorrow at 10', 'Thanks'):
            self.assertFalse(booking_context(confirmed_history(), text)['confirmed'])
        self.assertFalse(booking_context(confirmed_history('That costs $225.'), 'Yes')['confirmed'])
        self.assertFalse(booking_context([], 'Yes')['confirmed'])

    async def test_direct_booking_without_quote_never_reaches_http(self):
        tool = ToolFactory.create_external_tool(config('bookAppointment'), business_id='real-business')
        with patch('agents.tools.factory.execute_external_api', AsyncMock()) as execute:
            result = json.loads(await tool.ainvoke({}))
        self.assertEqual(result['code'], 'confirmation_required')
        execute.assert_not_called()

    async def test_finalization_uses_immutable_quote_and_cannot_add_items(self):
        tool = ToolFactory.create_external_tool(config('bookAppointment'), business_id='real-business')
        state = booking_context(confirmed_history(), 'Yes')
        token = BOOKING_CONTEXT.set(state)
        try:
            success = {'status': 'success', 'booking_id': '411629', 'total': '233.00'}
            with patch('agents.tools.factory.execute_external_api', AsyncMock(return_value=json.dumps(success))) as execute:
                await tool.ainvoke({'service_items': {'invented-extra': 99}, 'business_id': 'wrong'})
                second = json.loads(await tool.ainvoke({}))
            execute.assert_awaited_once()
            self.assertEqual(execute.call_args.kwargs['payload'], {'business_id': 'real-business',
                'agent_booking': True, 'confirmation_token': quote()['confirmation_token']})
            self.assertEqual(second['booking_id'], '411629')
        finally:
            BOOKING_CONTEXT.reset(token)

    async def test_preparing_quote_never_allows_booking_in_the_same_user_turn(self):
        prepare = ToolFactory.create_external_tool(config('prepare_booking_quote'), business_id='real-business')
        book = ToolFactory.create_external_tool(config('bookAppointment'), business_id='real-business')
        token = BOOKING_CONTEXT.set({'confirmed': True})
        try:
            with patch('agents.tools.factory.execute_external_api', AsyncMock(return_value=json.dumps(quote()))) as execute:
                await prepare.ainvoke({})
                output = json.loads(await book.ainvoke({}))
            self.assertEqual(output['code'], 'confirmation_required')
            execute.assert_awaited_once()
        finally:
            BOOKING_CONTEXT.reset(token)

    async def test_server_quote_replaces_a_misleading_model_summary_and_is_saved(self):
        instance = BaseAgent(model_name='test', openai_api_key=None, system_prompt='Help', tools=[],
                             client_timezone='Asia/Karachi', realtime_only=True)
        async def run(inputs, config):
            return {'messages': inputs['messages'] + [
                AIMessage(content='', tool_calls=[{'name': 'prepare_booking_quote', 'args': {}, 'id': 'q1'}]),
                ToolMessage(content=json.dumps(quote()), tool_call_id='q1'), AIMessage(content='Total is $225.') ]}
        instance.agent = SimpleNamespace(ainvoke=AsyncMock(side_effect=run))
        response = await instance.run('Book cleaning', 'chat')
        self.assertEqual(response, quote()['confirmation_text'])
        self.assertEqual(instance.last_tool_exchanges[0]['name'], 'prepare_booking_quote')
        messages = instance.agent.ainvoke.call_args.args[0]['messages']
        clocks = [message.content for message in messages if isinstance(message, SystemMessage)]
        self.assertTrue(any('Asia/Karachi' in text and 'Tomorrow:' in text for text in clocks))

    async def test_voice_needs_a_later_user_confirmation_too(self):
        instance = SimpleNamespace(booking_state={})
        state = realtime_booking_state(instance, [{'role': 'user', 'text': 'Yes'}])
        state.update(quote=quote(), prepared_at_turn=0)
        self.assertFalse(realtime_booking_state(instance, [{'role': 'user', 'text': 'Yes'}])['confirmed'])
        transcript = [{'role': 'user', 'text': 'Book cleaning'},
                      {'role': 'assistant', 'text': quote()['confirmation_text']},
                      {'role': 'user', 'text': 'Yes'}]
        self.assertTrue(realtime_booking_state(instance, transcript)['confirmed'])
        transcript[-1]['text'] = 'Yes but remove the windows'
        self.assertFalse(realtime_booking_state(instance, transcript)['confirmed'])

    async def test_delayed_transcription_cannot_turn_old_yes_into_quote_approval(self):
        instance = SimpleNamespace(booking_state={'quote': quote(), 'prepared_at_turn': -1,
                                                  'prepared_after_index': 0})
        old_yes = [{'role': 'assistant', 'text': 'Would you like deep cleaning?'},
                   {'role': 'user', 'text': 'Yes'}]
        self.assertFalse(realtime_booking_state(instance, old_yes)['confirmed'])
        actual_approval = old_yes + [{'role': 'assistant', 'text': quote()['confirmation_text']},
                                     {'role': 'user', 'text': 'Yes'}]
        self.assertTrue(realtime_booking_state(instance, actual_approval)['confirmed'])

    async def test_existing_saved_agents_receive_quote_tool_without_schema_mutation(self):
        source = config('bookAppointment')
        agent = SimpleNamespace(id=1, business_id='biz', tools=[source])
        before = json.dumps(source.json_schema, sort_keys=True)
        with patch('agents.tools.create_internal_tools', return_value=[]):
            tools = get_tools(agent)
        self.assertIn('prepare_booking_quote', [tool.name for tool in tools])
        self.assertEqual(json.dumps(source.json_schema, sort_keys=True), before)

    async def test_live_business_context_refreshes_saved_catalog_without_writing_agent(self):
        source = config('bookAppointment')
        agent = SimpleNamespace(id=4, business_id='biz', tools=[source])
        original = httpx.AsyncClient
        requests = []
        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={'status': 'success', 'system_prompt': 'Fresh niche rules and $280 service',
                'tools': [{'name': 'bookAppointment', 'url': source.url, 'description': 'Fresh schema',
                           'json_schema': {'type': 'object', 'properties': {'new_field': {'type': 'string'}}}}]})
        with patch('services.agent_context.httpx.AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs)):
            prompt, configs = await live_agent_context(agent)
        self.assertIn('$280', prompt)
        self.assertEqual(json.loads(requests[0].content), {'business_id': 'biz', 'agent_id': 4})
        self.assertIn('new_field', configs[0].json_schema['properties'])
        self.assertNotIn('new_field', source.json_schema['properties'])
