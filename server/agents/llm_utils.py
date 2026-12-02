import logging
from typing import Any
from langchain_openai import ChatOpenAI
from services.ai_credentials import AICredentialError, model_provider, require_api_key

logger = logging.getLogger(__name__)

def get_llm(model_name: str, temperature: float = 0.7, **kwargs) -> Any:
    """
    Returns a LangChain Chat Model instance based on the model name.
    Supported providers: OpenAI, Google (Gemini), DeepSeek, xAI (Grok).
    """
    
    provider = model_provider(model_name)
    if kwargs.get('strict_credentials') and provider != 'openai':
        raise AICredentialError('Lifetime AI currently supports OpenAI credentials only.')
    key = require_api_key(kwargs.get(f'{provider}_api_key'), provider)
    model_lower = model_name.lower()

    # 1. Google Gemini
    if "gemini" in model_lower:
        try:
            from langchain_google_genai import ChatGoogleGenerativeAI
            return ChatGoogleGenerativeAI(
                model=model_name,
                google_api_key=key,
                temperature=temperature
            )
        except ImportError:
            raise AICredentialError("Gemini dependencies are unavailable. Install the voice server requirements.") from None
    
    # 2. DeepSeek (Using OpenAI compatible client)
    if "deepseek" in model_lower:
        return ChatOpenAI(
            model=model_name,
            openai_api_key=key,
            base_url="https://api.deepseek.com",
            temperature=temperature
        )

    # 3. xAI Grok (Using OpenAI compatible client)
    if "grok" in model_lower:
        return ChatOpenAI(
            model=model_name,
            openai_api_key=key,
            base_url="https://api.x.ai/v1",
            temperature=temperature
        )

    # 4. OpenAI: Responses supports reasoning and function tools together.
    # Let reasoning models use their default sampling settings instead of
    # sending the agent's custom temperature, which some models reject.
    reasoning_model = model_lower.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4"))
    return ChatOpenAI(
        model=model_name,
        temperature=None if reasoning_model else temperature,
        openai_api_key=key,
        use_responses_api=True,
        output_version="responses/v1",
        # History is managed by our database. Carry encrypted reasoning between
        # tool calls within a run without requiring stored provider responses.
        store=False,
        include=["reasoning.encrypted_content"],
        **({'max_tokens': kwargs['max_tokens']} if kwargs.get('max_tokens') else {}),
    )
