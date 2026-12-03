import logging
import re
import traceback
import datetime
import warnings
from typing import List, Any, Dict, Optional, TYPE_CHECKING
from langchain_openai import ChatOpenAI
from langchain.agents import create_agent
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langgraph.checkpoint.memory import InMemorySaver
from langchain_core.tools import BaseTool

from agents.prompts import SYSTEM_PROMPT_TEMPLATE
from agents.llm_utils import get_llm

if TYPE_CHECKING:
    from rag.retriever import KnowledgeRetriever

# Suppress noisy LangChain/LangGraph deprecation warnings
warnings.filterwarnings("ignore", category=DeprecationWarning, module="langgraph")
# Specific fix for the user's reported warning
try:
    from langchain_core._api import LangChainPendingDeprecationWarning
    warnings.filterwarnings("ignore", category=LangChainPendingDeprecationWarning)
except ImportError:
    pass

logger = logging.getLogger(__name__)

class BaseAgent:
    """
    Unified Base Agent Core.
    Handles the common logic for both SMS and Voice channels.
    """

    def __init__(
        self,
        model_name: str,
        openai_api_key: Optional[str],
        system_prompt: str,
        tools: List[BaseTool],
        channel: str = "text",
        memory_k: int = 5,
        temperature: float = 0.7,
        business_id: Optional[int] = None,
        retriever: Optional["KnowledgeRetriever"] = None,
        **kwargs
    ):
        """
        Initialize the agent with configuration.

        Args:
            model_name: OpenAI model identifier (e.g., 'gpt-4o-mini')
            openai_api_key: API key for OpenAI
            system_prompt: Compiled system instructions from the database
            tools: List of LangChain tool instances
            channel: 'text' or 'voice' to handle formatting hints
            memory_k: Number of conversation turns to remember
            temperature: LLM temperature setting
            business_id: Optional business ID for RAG retrieval scoping
            retriever: Optional KnowledgeRetriever instance for RAG context injection
        """
        self.channel = channel
        self.tools = tools
        self.model_name = model_name
        self.business_id = business_id
        self._retriever = retriever
        self.last_tool_exchanges = []
        from agents.booking import BOOKING_RULES, valid_client_timezone
        self.client_timezone = valid_client_timezone(kwargs.pop('client_timezone', None))
        self.booking_state = {}
        if '### Booking rules (override older booking scripts)' not in system_prompt:
            system_prompt += '\n\n' + BOOKING_RULES
        from agents.support import SUPPORT_RULES
        if '### Support ticket continuity' not in system_prompt:
            system_prompt += '\n\n' + SUPPORT_RULES
        if any(tool.name == 'get_service_location_options' for tool in tools):
            from agents.location import LOCATION_AGENT_RULES
            system_prompt += '\n\n' + LOCATION_AGENT_RULES
        
        # Live transports use prompts and tools directly, without a text-model client.
        if kwargs.pop('realtime_only', False):
            self.base_prompt_text = system_prompt
            self.llm = None
            self.agent = None
            self.checkpointer = None
            return

        # 1. Initialize LLM using the utility (supports multiple providers)
        self.llm = get_llm(
            model_name=model_name,
            temperature=temperature,
            openai_api_key=openai_api_key,
            **kwargs
        )

        # 2. Initialize Memory (Persistence)
        # We only use checkpointer for Voice/Realtime if needed, 
        # but for text-based we will pass history manually from the DB.
        self.checkpointer = InMemorySaver()

        # 3. Create the Agent using create_agent
        # For SMS/Chat, we will pass history manually in the invoke call
        self.agent = create_agent(
            model=self.llm,
            tools=self.tools,
            system_prompt=system_prompt,
            checkpointer=self.checkpointer if channel == "voice" else None
        )

        # Store the base prompt text
        self.base_prompt_text = system_prompt

    async def hydrate_history(self, thread_id: str, history: List[Any]):
        """
        Note: This is now a no-op for text channels as we pass history directly in run().
        Keeping for interface compatibility.
        """
        pass

    async def ask(self, user_input: str, thread_id: str, additional_context: str = "", history: List[Any] = None) -> str:
        """Standard interface for getting a response."""
        return await self.run(user_input, thread_id, additional_context, history)

    def _print_execution_error(self, error: Exception, thread_id: str) -> None:
        """Print server-side error details and chained traceback with credentials redacted."""
        policy = getattr(self, 'runtime_policy', None) or {}
        details = (
            f"[BASE AGENT] Lifetime AI execution failed "
            f"(business={self.business_id}, thread={thread_id}, "
            f"channel={self.channel}, model={self.model_name}, "
            f"funding={policy.get('funding', 'unknown')}, "
            f"exception={type(error).__name__}, "
            f"status={getattr(error, 'status_code', None)}, "
            f"code={getattr(error, 'code', None)}, "
            f"request_id={getattr(error, 'request_id', None)}).\n"
        )
        # Format the exception chain without collecting stack-frame locals.
        details += ''.join(traceback.format_exception(type(error), error, error.__traceback__))
        for secret in (policy.get('api_key'), getattr(self, 'resolved_api_key', None)):
            if isinstance(secret, str) and secret:
                details = details.replace(secret, '[REDACTED]')
        # Authentication errors can echo a masked key as well as the full key.
        details = re.sub(r"\bsk-[A-Za-z0-9_.*-]+", '[REDACTED]', details)
        details = re.sub(
            r"(?i)\bBearer\s+[A-Za-z0-9._~+/*=-]+", 'Bearer [REDACTED]', details,
        )
        details = re.sub(
            r"(?i)(\b(?:api[_-]?key|authorization|x-token|access[_-]?token)\b[\"']?"
            r"\s*[:=]\s*[\"']?)(?:Bearer\s+)?[^\s,\"'}]+",
            r"\1[REDACTED]", details,
        )
        print(details, flush=True)

    async def run(self, user_input: str, thread_id: str, additional_context: str = "", history: List[Any] = None) -> str:
        """
        Execute the agent loop with a user message and DB-provided history.
        """
        from agents.support import (
            collect_ticket_receipts, is_acknowledgment, last_reply_confirmed_ticket, ticket_receipts,
        )
        self.last_tool_exchanges = []
        if is_acknowledgment(user_input) and last_reply_confirmed_ticket(history):
            return "You're welcome. Let us know if you need anything else."
        # Inject context into the input if provided
        full_input = user_input
        if additional_context:
            full_input = f"CONTEXT:\n{additional_context}\n\nUSER MESSAGE:\n{user_input}"

        # Convert DB history to LangChain messages
        lc_history = []
        if history:
            if getattr(self, 'runtime_policy', None):
                history = history[-10:]
            from langchain_core.messages import HumanMessage, AIMessage, ToolMessage
            import json
            for msg in history:
                if msg.role == "user":
                    lc_history.append(HumanMessage(content=msg.content[:4000] if getattr(self, 'runtime_policy', None) else msg.content))
                elif msg.role == "assistant":
                    for receipt in ticket_receipts(msg):
                        lc_history.append(AIMessage(content='', tool_calls=[{
                            'id': receipt['id'], 'name': receipt['name'], 'args': receipt['args']}]))
                        lc_history.append(ToolMessage(content=json.dumps(receipt['result']),
                                                      tool_call_id=receipt['id']))
                    lc_history.append(AIMessage(content=msg.content[:4000] if getattr(self, 'runtime_policy', None) else msg.content))

        try:
            # Prepare input: System prompt is already in the agent, 
            # we just pass history + current message.
            from langchain_core.messages import SystemMessage
            from agents.booking import clock_context
            input_data = {"messages": lc_history + [SystemMessage(content=clock_context(self.client_timezone)), ("user", full_input)]}
            
            config = {
                "configurable": {"thread_id": thread_id},
                "recursion_limit": 8 if getattr(self, 'runtime_policy', None) else 25,
            }
            
            # Execute agent
            result = await self.agent.ainvoke(input_data, config=config)
            self.last_tool_exchanges = collect_ticket_receipts(
                result.get('messages', [])[len(input_data['messages']):])
            
            quotes = [receipt['result'] for receipt in self.last_tool_exchanges if receipt['name'] == 'prepare_booking_quote']
            if quotes:
                # The customer sees the server's actual options/price, even if the
                # model attempted to paraphrase or omit a charge.
                return quotes[-1]['confirmation_text']
            # Extract text from the last message. Model content may be a list
            # of blocks; downstream channels and message storage expect a string.
            if "messages" in result and len(result["messages"]) > 0:
                response = str(result["messages"][-1].text)
                if response.strip():
                    return response
            
            return "I'm sorry, I couldn't generate a response."
        
        except Exception as e:
            if getattr(self, 'runtime_policy', None):
                self._print_execution_error(e, thread_id)
                return 'AI is temporarily unavailable. Please contact the business directly.'
            error_str = str(e)
            # Handle loop detection errors gracefully
            if "looping" in error_str.lower() or "loop detection" in error_str.lower():
                logger.warning(
                    "[BASE AGENT] Loop detection triggered (thread=%s). "
                    "The agent may have repeated itself. Error: %s",
                    thread_id, error_str
                )
                return "I apologize, but I seem to be having trouble processing your request. Could you please rephrase your question?"
            
            logger.error(f"[BASE AGENT] Error during execution: {e}", exc_info=True)
            return "I apologize, but I encountered an error processing your request."



    # ── Tool Schemas ──────────────────────────────────────────────────────────

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        """
        Returns OpenAI-compatible tool schemas for use in Realtime API sessions.
        """
        from langchain_core.utils.function_calling import convert_to_openai_function
        return [
            {
                "type": "function",
                "name": schema["name"],
                "description": schema["description"],
                "parameters": schema["parameters"]
            }
            for schema in [convert_to_openai_function(t) for t in self.tools]
        ]
