import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage, ToolMessage

from agents.base import BaseAgent
from agents.support import (
    SUPPORT_CONTEXT, conversation_context, is_acknowledgment, last_reply_confirmed_ticket,
)
from agents.tools.factory import ToolFactory
from tests.test_tool_business_context import config


def result(key='chat-ticket:3', ticket='648645'):
    return {'status': 'success', 'request_key': key,
            'ticket': {'id': ticket, 'subject': 'Booking form issue', 'status': 'open'}}


def receipt(key='chat-ticket:3'):
    return {'id': 'ticket-call-one', 'name': 'create_ticket',
            'args': {'subject': 'Booking form issue', 'description': 'Cannot book.'},
            'result': result(key)}


def history(key='chat-ticket:3'):
    return [SimpleNamespace(role='user', content='Please create a ticket.', tool_calls=[]),
            SimpleNamespace(role='assistant', content='Created ticket 648645.', tool_calls=[receipt(key)])]


def agent():
    instance = BaseAgent(model_name='test', openai_api_key='test', system_prompt='Old custom support script.',
                         tools=[], realtime_only=True)
    instance.agent = SimpleNamespace(ainvoke=AsyncMock())
    return instance


class SupportContinuityTests(unittest.IsolatedAsyncioTestCase):
    async def test_thank_you_after_ticket_confirmation_never_invokes_model_or_tools(self):
        instance = agent()
        for text in ('Ok Thank You', 'OK', 'thanks!', 'Got it.'):
            with self.subTest(text=text):
                reply = await instance.run(text, '3', history=history())
                self.assertIn("You're welcome", reply)
                instance.agent.ainvoke.assert_not_called()
                self.assertEqual(instance.last_tool_exchanges, [])

    async def test_existing_chat_without_tool_metadata_also_handles_the_reported_acknowledgment(self):
        instance = agent()
        legacy = [SimpleNamespace(role='assistant', content="I've created support ticket **648645**.", tool_calls=[])]
        self.assertTrue(last_reply_confirmed_ticket(legacy))
        await instance.run('Ok Thank You', '3', history=legacy)
        instance.agent.ainvoke.assert_not_called()

    async def test_ok_to_a_ticket_offer_is_not_mistaken_for_a_completed_ticket(self):
        instance = agent()
        instance.agent.ainvoke.return_value = {'messages': [AIMessage(content='Let me create that ticket.') ]}
        offered = [SimpleNamespace(role='assistant', content='Would you like me to create a ticket?', tool_calls=[])]
        await instance.run('OK', '3', history=offered)
        instance.agent.ainvoke.assert_awaited_once()

    async def test_real_new_request_after_thanks_still_reaches_model(self):
        instance = agent()
        instance.agent.ainvoke.return_value = {'messages': [AIMessage(content='Tell me about the billing problem.')]}
        await instance.run('Thanks, but I also have a different billing issue.', '3', history=history())
        instance.agent.ainvoke.assert_awaited_once()
        self.assertFalse(is_acknowledgment('Thanks, but I also have a different billing issue.'))

    async def test_tool_guard_blocks_duplicate_creation_even_if_model_tries_new_issue_on_thanks(self):
        tool = ToolFactory.create_external_tool(config(), business_id='biz')
        token = SUPPORT_CONTEXT.set(conversation_context(3, history(), 'Ok Thank You', 47))
        try:
            with patch('agents.tools.factory.execute_external_api', AsyncMock()) as execute:
                output = json.loads(await tool.ainvoke({'subject': 'Same problem', 'description': 'Still the same', 'new_issue': True}))
            self.assertEqual(output['code'], 'no_new_issue')
            execute.assert_not_called()
        finally:
            SUPPORT_CONTEXT.reset(token)

    async def test_reworded_followup_keeps_original_request_key_across_new_agent_instances(self):
        keys = []
        for turn, previous in ((45, []), (49, history())):
            tool = ToolFactory.create_external_tool(config(), business_id='biz')
            token = SUPPORT_CONTEXT.set(conversation_context(3, previous, 'Please follow up on the form problem.', turn))
            try:
                with patch('agents.tools.factory.execute_external_api', AsyncMock(return_value=json.dumps(result()))) as execute:
                    await tool.ainvoke({'subject': str(turn), 'description': 'Same problem with different wording'})
                keys.append(execute.call_args.kwargs['idempotency_key'])
                self.assertEqual(execute.call_args.kwargs['payload']['chat_id'], '3')
            finally:
                SUPPORT_CONTEXT.reset(token)
        self.assertEqual(keys, ['chat-ticket:3', 'chat-ticket:3'])

    async def test_distinct_new_issue_gets_its_own_key_and_followups_reuse_it(self):
        tool = ToolFactory.create_external_tool(config(), business_id='biz')
        token = SUPPORT_CONTEXT.set(conversation_context(3, history(), 'Open a separate ticket for the billing issue.', 50))
        try:
            with patch('agents.tools.factory.execute_external_api', AsyncMock(return_value=json.dumps(result('chat-ticket:3:message:50')))) as execute:
                await tool.ainvoke({'subject': 'Billing issue', 'description': 'New issue', 'new_issue': True})
                await tool.ainvoke({'subject': 'Billing retry', 'description': 'Same new issue'})
            self.assertEqual([call.kwargs['idempotency_key'] for call in execute.call_args_list],
                             ['chat-ticket:3:message:50', 'chat-ticket:3:message:50'])
        finally:
            SUPPORT_CONTEXT.reset(token)
        next_turn = conversation_context(3, history('chat-ticket:3:message:50'), 'Any update?', 51)
        self.assertEqual(next_turn['ticket_request_key'], 'chat-ticket:3:message:50')

    async def test_parallel_conversations_do_not_share_ticket_context(self):
        async def invoke(chat_id):
            token = SUPPORT_CONTEXT.set(conversation_context(chat_id, [], 'Please open a ticket.', chat_id))
            try:
                await asyncio.sleep(0)
                tool = ToolFactory.create_external_tool(config(), business_id='biz')
                await tool.ainvoke({'subject': 'Help', 'description': 'Issue'})
            finally:
                SUPPORT_CONTEXT.reset(token)
        with patch('agents.tools.factory.execute_external_api', AsyncMock(return_value=json.dumps(result()))) as execute:
            await asyncio.gather(invoke(3), invoke(4))
        self.assertEqual({(call.kwargs['payload']['chat_id'], call.kwargs['idempotency_key'])
                          for call in execute.call_args_list}, {('3', 'chat-ticket:3'), ('4', 'chat-ticket:4')})
        self.assertIsNone(SUPPORT_CONTEXT.get())

    async def test_successful_tool_receipt_is_captured_and_replayed_as_tool_history(self):
        instance = agent()
        async def execute(inputs, config):
            return {'messages': inputs['messages'] + [
                AIMessage(content='', tool_calls=[{'id': 'ticket-call-one', 'name': 'create_ticket',
                                                  'args': receipt()['args']}]),
                ToolMessage(content=json.dumps(result()), tool_call_id='ticket-call-one'),
                AIMessage(content='Created ticket 648645.'),
            ]}
        instance.agent.ainvoke.side_effect = execute
        await instance.run('Please open a ticket.', '3')
        self.assertEqual(instance.last_tool_exchanges, [receipt()])
        fresh = agent()
        fresh.agent.ainvoke.return_value = {'messages': [AIMessage(content='Your existing ticket is 648645.')]}
        await fresh.run('Any update?', '3', history=history())
        inputs = fresh.agent.ainvoke.call_args.args[0]['messages']
        restored = [message for message in inputs if isinstance(message, ToolMessage)]
        self.assertEqual(len(restored), 1)
        self.assertEqual(json.loads(restored[0].content)['ticket']['id'], '648645')
        self.assertEqual(fresh.last_tool_exchanges, [])

    async def test_chat_service_saves_receipts_and_resets_context(self):
        from services.langchain_service import get_chat_response
        captured = []
        async def ask(*args, **kwargs):
            captured.append(dict(SUPPORT_CONTEXT.get()))
            return 'Created ticket 648645.'
        instance = SimpleNamespace(runtime_policy=None, business_id='biz', ask=AsyncMock(side_effect=ask),
                                   last_tool_exchanges=[receipt()])
        with patch('services.langchain_service.AgentFactory.create_sms_agent', AsyncMock(return_value=instance)), \
             patch('services.langchain_service._load_history_from_db', AsyncMock(return_value=[])), \
             patch('services.langchain_service.save_message', AsyncMock(return_value=SimpleNamespace(id=45))) as save:
            await get_chat_response(2, 3, 'Please create a ticket.')
        self.assertEqual(captured[0]['chat_id'], '3')
        self.assertEqual(save.call_args.kwargs['tool_calls'], [receipt()])
        self.assertIsNone(SUPPORT_CONTEXT.get())

    async def test_runtime_rules_apply_to_existing_saved_custom_prompts(self):
        self.assertIn('Old custom support script.', agent().base_prompt_text)
        self.assertIn('### Support ticket continuity', agent().base_prompt_text)
        self.assertIn('An empty customer lookup does not invalidate a ticket', agent().base_prompt_text)
