import logging
from typing import Optional, Any, Tuple
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.database import AsyncSessionLocal
from models.agent import AIAgent
from models.business import BusinessConfiguration
from models.system import SystemSetting
from agents.sms_agent import SMSAgent
from agents.voice_agent import VoiceAgent
from agents.tools import get_tools
from services.agent_context import live_agent_context
from types import SimpleNamespace
from rag.retriever import KnowledgeRetriever
from services.lifetime_runtime import LifetimeRuntime
from services.ai_credentials import AICredentialError, model_credentials, model_provider
from services.realtime_voices import resolve_realtime_voice
from services.realtime_provider import (
    RealtimeProviderError, get_realtime_client_class, get_realtime_provider,
)

logger = logging.getLogger(__name__)

class AgentFactory:
    """
    Factory to create and configure specific agents for different channels.
    """

    @staticmethod
    async def create_sms_agent(
        agent_id: int, 
        twilio_client: Optional[Any] = None,
        call_sid: Optional[str] = None,
        runtime_policy: Optional[dict] = None,
        client_timezone: Optional[str] = None,
    ) -> SMSAgent:
        """
        Loads agent configuration from DB and returns a configured SMSAgent.
        """
        async with AsyncSessionLocal() as session:
            # 1. Fetch Agent and Tools
            result = await session.execute(
                select(AIAgent)
                .options(selectinload(AIAgent.tools))
                .where(AIAgent.id == agent_id)
            )
            agent_config = result.scalar_one_or_none()
            
            if not agent_config:
                raise ValueError(f"Agent {agent_id} not found.")

            # 2. Fetch System Settings for model names and provider credentials.
            sys_result = await session.execute(select(SystemSetting).limit(1))
            sys_settings = sys_result.scalar_one_or_none() or SystemSetting()
            text_model = sys_settings.ai_model('text')
            policy = runtime_policy if runtime_policy is not None else await LifetimeRuntime.context(agent_config.business_id, purpose='text')
            if policy:
                text_model = policy['model']
            credentials = model_credentials(text_model, sys_settings, policy)

            # 3. Get Tools
            prompt, configs = await live_agent_context(agent_config)
            tool_agent = SimpleNamespace(id=agent_config.id, business_id=agent_config.business_id, tools=configs)
            tools = get_tools(tool_agent, twilio_client, call_sid, client_timezone=client_timezone)

            # 4. Instantiate SMSAgent with RAG retriever
            instance = SMSAgent(
                model_name=text_model,
                system_prompt=prompt,
                client_timezone=client_timezone,
                tools=tools,
                temperature=agent_config.temperature or 0.7,
                business_id=agent_config.business_id,
                retriever=KnowledgeRetriever,
                **credentials, max_tokens=1024 if policy else None,
            )
            instance.runtime_policy = policy
            instance.resolved_api_key = credentials[f'{model_provider(text_model)}_api_key']
            return instance

    @staticmethod
    async def get_voice_runtime_settings(
        business_id: str,
        session: AsyncSession,
        runtime_policy: Optional[dict] = None,
    ) -> Tuple[SystemSetting, Optional[dict]]:
        """Load settings with the supplied DB session and reject unavailable voice providers."""
        result = await session.execute(select(SystemSetting).limit(1))
        sys_settings = result.scalar_one_or_none() or SystemSetting()
        policy = runtime_policy if runtime_policy is not None else await LifetimeRuntime.context(
            business_id, purpose='realtime', feature='calling_agent'
        )
        realtime_model = policy['model'] if policy else sys_settings.ai_model('realtime')
        get_realtime_provider(realtime_model)
        try:
            model_credentials(realtime_model, sys_settings, policy)
        except AICredentialError as exc:
            raise RealtimeProviderError(str(exc)) from None
        get_realtime_client_class(realtime_model)
        return sys_settings, policy

    @staticmethod
    async def create_voice_agent(
        agent_id: int,
        twilio_client: Optional[Any] = None,
        call_sid: Optional[str] = None,
        realtime_only: bool = False,
        client_timezone: Optional[str] = None,
        runtime_policy: Optional[dict] = None,
    ) -> VoiceAgent:
        """
        Loads agent configuration from DB and returns a configured VoiceAgent.
        """
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(AIAgent)
                .options(selectinload(AIAgent.tools))
                .where(AIAgent.id == agent_id)
            )
            agent_config = result.scalar_one_or_none()
            
            if not agent_config:
                raise ValueError(f"Agent {agent_id} not found.")

            # 2. Resolve the effective model and validate its realtime provider.
            sys_settings, policy = await AgentFactory.get_voice_runtime_settings(
                agent_config.business_id, session, runtime_policy=runtime_policy
            )
            realtime_model = sys_settings.ai_model('realtime')
            if policy:
                realtime_model = policy['model']
            credentials = model_credentials(realtime_model, sys_settings, policy)

            # 3. Get Tools
            prompt, configs = await live_agent_context(agent_config)
            tool_agent = SimpleNamespace(id=agent_config.id, business_id=agent_config.business_id, tools=configs)
            tools = get_tools(tool_agent, twilio_client, call_sid, client_timezone=client_timezone)
            if client_timezone:
                prompt += (f"\nClient timezone from browser metadata: {client_timezone}. "
                           "Interpret requested times in this timezone automatically and state it when confirming; "
                           "never ask the client to select a timezone.")

            # 4. Instantiate VoiceAgent with RAG retriever
            instance = VoiceAgent(
                model_name=realtime_model,
                system_prompt=prompt,
                client_timezone=client_timezone,
                tools=tools,
                temperature=agent_config.temperature or 0.8,
                voice=resolve_realtime_voice(realtime_model, agent_config.voice),
                vad_threshold=agent_config.vad_threshold or 0.5,
                silence_duration_ms=agent_config.silence_duration_ms or 1000,
                business_id=agent_config.business_id,
                retriever=KnowledgeRetriever,
                **credentials,
                realtime_only=realtime_only,
            )
            instance.runtime_policy = policy
            instance.resolved_api_key = credentials[f'{model_provider(realtime_model)}_api_key']
            return instance
