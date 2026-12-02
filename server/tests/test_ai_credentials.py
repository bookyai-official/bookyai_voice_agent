"""Database credentials, provider isolation, and SDK environment-fallback regressions."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException

from agents import factory, llm_utils
from api.routes.agent import get_voice_preview
from models.system import SystemSetting
# Register the agent relationships, as main.py does during app startup.
import models.tool
import models.call
from rag.embeddings import EmbeddingProvider
from services import openai_summary
from services.ai_credentials import AICredentialError, model_credentials, require_api_key
from services.lifetime_runtime import LifetimeRuntime
from services.realtime_provider import RealtimeProviderError

MODELS = {'openai': 'gpt-5-test', 'gemini': 'gemini-test', 'grok': 'grok-test', 'deepseek': 'deepseek-test'}
ENV_KEYS = {name: 'env-key-must-not-be-used' for name in
            ('OPENAI_API_KEY', 'GOOGLE_API_KEY', 'GEMINI_API_KEY', 'XAI_API_KEY', 'DEEPSEEK_API_KEY')}


def system_settings(**overrides):
    values = {f'{provider}_api_key': f' db-{provider} ' for provider in MODELS}
    return SystemSetting(**{**values, 'text_model': 'gpt-5-test', 'summary_model': 'gpt-5-test',
                            'realtime_llm_model': 'gpt-realtime-test', **overrides})


def result(value):
    return Mock(scalar_one_or_none=Mock(return_value=value))


def session_context(*values):
    context = AsyncMock()
    db = context.__aenter__.return_value
    db.execute.side_effect = [result(value) for value in values]
    return context, db


class CredentialResolverTests(unittest.TestCase):
    def test_each_model_receives_only_its_database_provider_key(self):
        for provider, model in MODELS.items():
            with self.subTest(provider=provider), patch.dict(os.environ, ENV_KEYS):
                credentials = model_credentials(model, system_settings())
                self.assertEqual(credentials[f'{provider}_api_key'], f'db-{provider}')
                self.assertFalse(credentials['strict_credentials'])
                for other in MODELS.keys() - {provider}:
                    self.assertIsNone(credentials[f'{other}_api_key'])

    def test_missing_database_key_never_uses_environment_or_another_provider(self):
        for provider, model in MODELS.items():
            for missing in (None, '', '   '):
                with self.subTest(provider=provider, missing=missing), patch.dict(os.environ, ENV_KEYS):
                    config = system_settings(**{f'{provider}_api_key': missing})
                    with self.assertRaises(AICredentialError) as error:
                        model_credentials(model, config)
                    self.assertEqual(error.exception.status_code, 503)
                    self.assertIn('System Settings', str(error.exception))
                    self.assertNotIn('db-', str(error.exception))
                    self.assertNotIn('env-key', str(error.exception))

    def test_reserved_customer_key_overrides_database_without_exposing_other_keys(self):
        credentials = model_credentials('gpt-5-test', system_settings(), {'api_key': ' reserved-customer '})
        self.assertEqual(credentials['openai_api_key'], 'reserved-customer')
        self.assertTrue(credentials['strict_credentials'])
        for provider in ('gemini', 'grok', 'deepseek'):
            self.assertIsNone(credentials[f'{provider}_api_key'])

    def test_missing_customer_key_does_not_fall_back_to_platform(self):
        with self.assertRaises(AICredentialError):
            model_credentials('gpt-5-test', system_settings(), {})
        with self.assertRaises(AICredentialError):
            model_credentials('gemini-test', system_settings(), {'api_key': 'customer'})


class LLMClientCredentialTests(unittest.TestCase):
    def test_openai_compatible_clients_receive_explicit_provider_keys(self):
        for provider in ('openai', 'grok', 'deepseek'):
            with self.subTest(provider=provider), patch.dict(os.environ, ENV_KEYS), patch.object(llm_utils, 'ChatOpenAI') as client:
                llm_utils.get_llm(MODELS[provider], **model_credentials(MODELS[provider], system_settings()))
                self.assertEqual(client.call_args.kwargs['openai_api_key'], f'db-{provider}')
                if provider == 'openai':
                    self.assertTrue(client.call_args.kwargs['use_responses_api'])
                    self.assertIsNone(client.call_args.kwargs['temperature'])
                else:
                    self.assertIn(provider if provider == 'deepseek' else 'x.ai', client.call_args.kwargs['base_url'])

    def test_gemini_client_receives_explicit_database_key(self):
        with patch('langchain_google_genai.ChatGoogleGenerativeAI') as client, patch.dict(os.environ, ENV_KEYS):
            llm_utils.get_llm('gemini-test', **model_credentials('gemini-test', system_settings()))
        self.assertEqual(client.call_args.kwargs['google_api_key'], 'db-gemini')

    def test_low_level_clients_cannot_infer_missing_credentials_from_environment(self):
        for provider, model in MODELS.items():
            with self.subTest(provider=provider), patch.dict(os.environ, ENV_KEYS), patch.object(llm_utils, 'ChatOpenAI') as client:
                with self.assertRaises(AICredentialError):
                    llm_utils.get_llm(model)
                client.assert_not_called()


class AgentFactoryCredentialsTests(unittest.IsolatedAsyncioTestCase):
    async def create(self, config, voice=False, policy=None):
        agent_config = SimpleNamespace(id=7, business_id='business', temperature=.7, voice='alloy',
            vad_threshold=.5, silence_duration_ms=1000, get_compiled_prompt=lambda: 'Help customers.')
        context, db = session_context(agent_config, config)
        target = 'VoiceAgent' if voice else 'SMSAgent'
        with patch.object(factory, 'AsyncSessionLocal', return_value=context), \
                patch.object(factory.LifetimeRuntime, 'context', AsyncMock(return_value=policy)), \
                patch.object(factory, 'get_tools', return_value=[]), \
                patch.object(factory, 'get_realtime_client_class'), \
                patch.object(factory, target, return_value=SimpleNamespace()) as constructor:
            method = factory.AgentFactory.create_voice_agent if voice else factory.AgentFactory.create_sms_agent
            actual = await method(agent_id=7, **({'realtime_only': True} if voice else {}))
        self.assertIn('core_systemsetting', str(db.execute.call_args_list[1].args[0]))
        return actual, constructor

    async def test_chat_factory_loads_database_keys_for_each_provider(self):
        for provider, model in MODELS.items():
            with self.subTest(provider=provider), patch.dict(os.environ, ENV_KEYS):
                actual, constructor = await self.create(system_settings(text_model=model))
                self.assertEqual(actual.resolved_api_key, f'db-{provider}')
                self.assertEqual(constructor.call_args.kwargs[f'{provider}_api_key'], f'db-{provider}')

    async def test_realtime_factory_uses_the_database_key_for_each_voice_provider(self):
        for provider, model in (('openai', 'gpt-realtime-test'), ('gemini', 'gemini-live-test')):
            with self.subTest(provider=provider), patch.dict(os.environ, ENV_KEYS):
                actual, constructor = await self.create(system_settings(realtime_llm_model=model), voice=True)
                self.assertEqual(actual.resolved_api_key, f'db-{provider}')
                self.assertEqual(constructor.call_args.kwargs[f'{provider}_api_key'], f'db-{provider}')

    async def test_missing_platform_voice_key_fails_before_constructing_voice_agent(self):
        for provider, model in (('openai', 'gpt-realtime-test'), ('gemini', 'gemini-live-test')):
            with self.subTest(provider=provider), patch.dict(os.environ, ENV_KEYS):
                with self.assertRaises(RealtimeProviderError) as error:
                    await self.create(system_settings(realtime_llm_model=model, **{f'{provider}_api_key': ''}), voice=True)
                self.assertIn('System Settings', str(error.exception))

    async def test_customer_agent_remains_bound_to_its_tenant_key(self):
        actual, constructor = await self.create(system_settings(), policy={'model': 'gpt-5-test', 'api_key': 'customer-key'})
        self.assertEqual(actual.resolved_api_key, 'customer-key')
        self.assertTrue(constructor.call_args.kwargs['strict_credentials'])
        self.assertIsNone(constructor.call_args.kwargs['gemini_api_key'])


class SummaryCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def test_summaries_resolve_each_provider_from_system_setting(self):
        for provider, model in MODELS.items():
            with self.subTest(provider=provider), patch.dict(os.environ, ENV_KEYS):
                context, _ = session_context(system_settings(summary_model=model))
                chat = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(text='Summary.')))
                with patch.object(openai_summary, 'AsyncSessionLocal', return_value=context), \
                        patch.object(openai_summary, 'get_llm', return_value=chat) as create:
                    actual = await openai_summary.generate_call_summary([{'role': 'user', 'text': 'Help'}])
                self.assertEqual(actual, 'Summary.')
                self.assertEqual(create.call_args.kwargs[f'{provider}_api_key'], f'db-{provider}')


class VoicePreviewCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_uses_database_key_even_when_environment_key_is_set(self):
        db = SimpleNamespace(execute=AsyncMock(return_value=result(system_settings())))
        client = AsyncMock()
        client.post.return_value = httpx.Response(200, content=b'audio', request=httpx.Request('POST', 'https://api.openai.com/v1/audio/speech'))
        context = AsyncMock()
        context.__aenter__.return_value = client
        with patch('api.routes.agent.httpx.AsyncClient', return_value=context), patch.dict(os.environ, ENV_KEYS):
            response = await get_voice_preview('alloy', db)
        self.assertEqual(response.media_type, 'audio/mpeg')
        self.assertEqual(client.post.call_args.kwargs['headers']['Authorization'], 'Bearer db-openai')

    async def test_missing_preview_key_returns_configuration_error_without_provider_call(self):
        for config in (None, system_settings(openai_api_key='')):
            with self.subTest(configured=config is not None):
                db = SimpleNamespace(execute=AsyncMock(return_value=result(config)))
                with patch('api.routes.agent.httpx.AsyncClient') as client, patch.dict(os.environ, ENV_KEYS):
                    with self.assertRaises(HTTPException) as error:
                        await get_voice_preview('alloy', db)
                self.assertEqual(error.exception.status_code, 503)
                self.assertIn('System Settings', error.exception.detail)
                client.assert_not_called()


class EmbeddingCredentialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        EmbeddingProvider.clear_cache()
        self.addCleanup(EmbeddingProvider.clear_cache)

    async def test_database_key_rotation_replaces_cached_clients(self):
        for provider in ('openai', 'gemini'):
            with self.subTest(provider=provider):
                config = system_settings(embedding_provider=provider, embedding_model='embedding-test')
                db = SimpleNamespace(execute=AsyncMock(return_value=result(config)))
                first, second = object(), object()
                with patch.object(LifetimeRuntime, 'context', AsyncMock(return_value=None)), \
                        patch.object(EmbeddingProvider, '_create_embedder', side_effect=[first, second]) as create:
                    a = await EmbeddingProvider.get_embedder(db, 'business')
                    b = await EmbeddingProvider.get_embedder(db, 'business')
                    setattr(config, f'{provider}_api_key', 'rotated-key')
                    c = await EmbeddingProvider.get_embedder(db, 'business')
                self.assertIs(a, b)
                self.assertIsNot(a, c)
                self.assertEqual(create.call_count, 2)
                self.assertEqual(create.call_args.args[2], 'rotated-key')

    async def test_deleting_database_key_disables_an_existing_cached_client(self):
        config = system_settings(embedding_provider='openai', embedding_model='embedding-test')
        db = SimpleNamespace(execute=AsyncMock(return_value=result(config)))
        with patch.object(LifetimeRuntime, 'context', AsyncMock(return_value=None)), \
                patch.object(EmbeddingProvider, '_create_embedder') as create, patch.dict(os.environ, ENV_KEYS):
            await EmbeddingProvider.get_embedder(db, 'business')
            config.openai_api_key = ''
            with self.assertRaises(AICredentialError):
                await EmbeddingProvider.get_embedder(db, 'business')
            create.assert_called_once()

    def test_embedding_sdks_cannot_read_missing_keys_from_environment(self):
        for provider, target in (('openai', 'langchain_openai.OpenAIEmbeddings'),
                                 ('gemini', 'langchain_google_genai.GoogleGenerativeAIEmbeddings')):
            with self.subTest(provider=provider), patch.dict(os.environ, ENV_KEYS), patch(target) as client:
                with self.assertRaises(AICredentialError):
                    EmbeddingProvider._create_embedder(provider, 'embedding-test', None)
                client.assert_not_called()


if __name__ == '__main__':
    unittest.main()
