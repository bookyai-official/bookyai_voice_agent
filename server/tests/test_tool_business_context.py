import json
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from langchain_core.utils.function_calling import convert_to_openai_function

from agents.tools import get_tools
from agents.booking import BOOKING_CONTEXT
from agents.tools.factory import BUSINESS_TOOL_ENDPOINTS, ToolFactory


def config(name='create_ticket', **changes):
    values = dict(name=name, description='Test built-in tool', tool_type='webhook',
                  url='http://django.internal:8000' + BUSINESS_TOOL_ENDPOINTS.get(name, '/custom') + '/',
                  method='POST', timeout_seconds=30,
                  json_schema={'type': 'object', 'properties': {
                      'business_id': {'type': 'string'},
                      'subject': {'type': 'string'}, 'description': {'type': 'string'},
                  }, 'required': ['business_id'], 'additionalProperties': False})
    values.update(changes)
    return SimpleNamespace(**values)


class ToolBusinessContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_builtin_tools_inject_the_database_business_without_model_arguments(self):
        for name in BUSINESS_TOOL_ENDPOINTS:
            with self.subTest(name=name):
                source = config(name)
                before = deepcopy(source.json_schema)
                tool = ToolFactory.create_external_tool(source, business_id='real-business')
                exposed = convert_to_openai_function(tool)['parameters']
                self.assertNotIn('business_id', exposed['properties'])
                self.assertNotIn('business_id', exposed.get('required', []))
                with patch('agents.tools.factory.execute_external_api', AsyncMock(return_value='{}')) as execute:
                    output = json.loads(await tool.ainvoke({}))
                if name == 'bookAppointment':
                    self.assertEqual(output['code'], 'confirmation_required')
                    execute.assert_not_called()
                else:
                    self.assertEqual(execute.call_args.kwargs['payload'], {'business_id': 'real-business'})
                self.assertEqual(source.json_schema, before)

    async def test_wrong_missing_or_malformed_model_ids_cannot_override_the_agent(self):
        tool = ToolFactory.create_external_tool(config(), business_id='real-business')
        for supplied in (None, '', 'other-business', 123):
            with self.subTest(supplied=supplied), patch('agents.tools.factory.execute_external_api', AsyncMock(return_value='{}')) as execute:
                await tool.ainvoke({'business_id': supplied, 'subject': 'Help', 'description': 'Service issue'})
                payload = execute.call_args.kwargs['payload']
                self.assertEqual(payload['business_id'], 'real-business')
                self.assertEqual(payload['subject'], 'Help')

    async def test_user_input_validation_still_blocks_invalid_ticket_arguments(self):
        tool = ToolFactory.create_external_tool(config(), business_id='real-business')
        with patch('agents.tools.factory.execute_external_api', AsyncMock()) as execute:
            result = json.loads(await tool.ainvoke({'subject': 123}))
        self.assertEqual(result['code'], 'invalid_request')
        execute.assert_not_called()

    async def test_custom_tool_schema_and_business_argument_are_preserved(self):
        for source in (config(url='https://custom.example/custom-ticket/'),
                       config(name='custom_tool', url='https://custom.example/bookings/api/create-ticket/')):
            with self.subTest(name=source.name, url=source.url):
                tool = ToolFactory.create_external_tool(source, business_id='real-business')
                self.assertIn('business_id', convert_to_openai_function(tool)['parameters']['properties'])
                with patch('agents.tools.factory.execute_external_api', AsyncMock(return_value='{}')) as execute:
                    await tool.ainvoke({'business_id': 'custom-value'})
                self.assertEqual(execute.call_args.kwargs['payload']['business_id'], 'custom-value')

    async def test_both_businesses_remain_isolated_when_tools_are_built_together(self):
        tools = [ToolFactory.create_external_tool(config(), business_id=business)
                 for business in ('business-one', 'business-two')]
        with patch('agents.tools.factory.execute_external_api', AsyncMock(return_value='{}')) as execute:
            for tool in tools:
                await tool.ainvoke({})
        self.assertEqual([call.kwargs['payload']['business_id'] for call in execute.call_args_list],
                         ['business-one', 'business-two'])

    async def test_agent_assembly_binds_saved_and_automatically_added_location_tools(self):
        agent = SimpleNamespace(id=1, business_id='real-business',
                                tools=[config('bookAppointment'), config('lookup_customer_context'), config()])
        with patch('agents.tools.create_internal_tools', return_value=[]):
            tools = get_tools(agent, call_sid='call-one')
        self.assertEqual(len(tools), 5)
        with patch('agents.tools.factory.execute_external_api', AsyncMock(return_value='{}')) as execute:
            for tool in tools:
                if tool.name == 'bookAppointment':
                    continue
                payload = {'service_id': 'demo'} if tool.name == 'get_service_location_options' else {}
                await tool.ainvoke(payload)
        self.assertEqual(execute.await_count, 4)
        self.assertTrue(all(call.kwargs['payload']['business_id'] == 'real-business'
                            for call in execute.call_args_list))

    async def test_booking_retry_key_uses_bound_business_even_if_model_changes_it(self):
        tool = ToolFactory.create_external_tool(config('bookAppointment'),
                                                business_id='real-business', operation_scope='one-call')
        token = BOOKING_CONTEXT.set({'quote': {'confirmation_token': 'signed-quote'}, 'confirmed': True})
        try:
            with patch('agents.tools.factory.execute_external_api', AsyncMock(return_value='{}')) as execute:
                await tool.ainvoke({'business_id': 'wrong-one'})
                await tool.ainvoke({'business_id': 'wrong-two'})
        finally:
            BOOKING_CONTEXT.reset(token)
        self.assertEqual(execute.call_args_list[0].kwargs['idempotency_key'],
                         execute.call_args_list[1].kwargs['idempotency_key'])

    async def test_missing_runtime_business_is_rejected_before_tool_execution(self):
        with self.assertRaisesRegex(ValueError, 'owning agent business ID'):
            ToolFactory.create_external_tool(config(), business_id='')
