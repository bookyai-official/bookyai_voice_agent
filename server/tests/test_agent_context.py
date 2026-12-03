"""Context outages must be diagnosable without exposing upstream internals."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException

from api.routes import chat, widget
from services.agent_context import AgentContextUnavailable, live_agent_context


class AgentContextTests(unittest.IsolatedAsyncioTestCase):
    def agent(self, tools=None):
        return SimpleNamespace(
            id=5, business_id='business', tools=tools if tools is not None else [SimpleNamespace(
                name='bookAppointment', url='https://django.example/bookings/api/create-booking/')],
            get_compiled_prompt=Mock(return_value='Saved catalog'),
        )

    async def fetch(self, agent, handler):
        original_client = httpx.AsyncClient
        with patch('services.agent_context.httpx.AsyncClient',
                   lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs)):
            return await live_agent_context(agent)

    async def test_empty_read_timeout_becomes_safe_error_with_useful_log(self):
        agent = self.agent()
        def timeout(request):
            raise httpx.ReadTimeout('', request=request)
        with self.assertLogs('services.agent_context', level='WARNING') as logs:
            with self.assertRaises(AgentContextUnavailable) as error:
                await self.fetch(agent, timeout)
        self.assertEqual(error.exception.status_code, 503)
        self.assertIn('temporarily unavailable', str(error.exception))
        self.assertIsInstance(error.exception.__cause__, httpx.ReadTimeout)
        self.assertIn('ReadTimeout', logs.output[0])
        self.assertIn('agent_id=5 host=django.example', logs.output[0])
        agent.get_compiled_prompt.assert_not_called()

    async def test_http_failure_is_logged_without_upstream_body_or_credentials(self):
        agent = self.agent()
        agent.tools[0].url = 'https://user:secret@django.example/bookings/api/create-booking/?token=secret'
        with self.assertLogs('services.agent_context', level='WARNING') as logs:
            with self.assertRaises(AgentContextUnavailable) as error:
                await self.fetch(agent, lambda request: httpx.Response(500, text='private database details'))
        self.assertIn('status=500', logs.output[0])
        self.assertNotIn('secret', str(error.exception) + ''.join(logs.output))
        self.assertNotIn('private database details', str(error.exception) + ''.join(logs.output))
        agent.get_compiled_prompt.assert_not_called()

    async def test_invalid_json_and_context_envelopes_return_service_error(self):
        responses = [httpx.Response(200, text='not json'), httpx.Response(200, json=[]),
                     httpx.Response(200, json={'status': 'error'}),
                     httpx.Response(200, json={'status': 'success', 'system_prompt': 'Help'})]
        for response in responses:
            with self.subTest(response=response.content), self.assertLogs('services.agent_context', level='WARNING'):
                with self.assertRaises(AgentContextUnavailable):
                    await self.fetch(self.agent(), lambda request: response)

    async def test_non_booking_agents_do_not_depend_on_context_service(self):
        agent = self.agent(tools=[])
        with patch('services.agent_context.httpx.AsyncClient') as client:
            self.assertEqual(await live_agent_context(agent), ('Saved catalog', []))
        client.assert_not_called()


class ChatContextFailureTests(unittest.IsolatedAsyncioTestCase):
    def session(self):
        db = AsyncMock()
        db.execute.return_value = Mock(scalar_one_or_none=Mock(return_value=SimpleNamespace(
            id=5, business_id='business', active=True)))
        return db

    async def test_widget_returns_503_when_context_is_unavailable(self):
        context = AsyncMock()
        context.__aenter__.return_value = self.session()
        with patch.object(widget, 'AsyncSessionLocal', return_value=context), \
                patch.object(widget, 'get_or_create_chat', AsyncMock(return_value=SimpleNamespace(id=1, enable_ai=True))), \
                patch.object(widget.UsageService, 'has_feature_access', AsyncMock(return_value=True)), \
                patch.object(widget.UsageService, 'has_remaining_usage', AsyncMock(return_value=True)), \
                patch.object(widget, 'get_chat_response', AsyncMock(side_effect=AgentContextUnavailable('Please retry.'))):
            with self.assertRaises(HTTPException) as error:
                await widget.widget_chat(5, widget.WidgetMessageRequest(message='Hello', session_key='widget'))
        self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(error.exception.detail, 'Please retry.')

    async def test_studio_returns_503_without_charging_successful_usage(self):
        with patch('services.chat_service.get_or_create_chat', AsyncMock(return_value=SimpleNamespace(id=1))), \
                patch.object(chat.UsageService, 'has_remaining_usage', AsyncMock(return_value=True)), \
                patch.object(chat.UsageService, 'update_usage', AsyncMock()) as update_usage, \
                patch('services.langchain_service.get_chat_response', AsyncMock(side_effect=AgentContextUnavailable('Please retry.'))):
            with self.assertRaises(HTTPException) as error:
                await chat.agent_chat_test(5, {'messages': [{'content': 'Hello'}]}, self.session())
        self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(error.exception.detail, 'Please retry.')
        update_usage.assert_not_called()
