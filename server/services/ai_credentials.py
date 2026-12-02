"""Resolve provider credentials explicitly; SDK environment fallbacks are never used."""
from services.lifetime_runtime import RuntimeDenied

PROVIDERS = {'openai': 'OpenAI', 'gemini': 'Gemini', 'grok': 'Grok', 'deepseek': 'DeepSeek'}


class AICredentialError(RuntimeDenied):
    def __init__(self, message):
        super().__init__(message, status_code=503)


def model_provider(model_name):
    normalized = (model_name or '').lower()
    for provider in ('gemini', 'deepseek', 'grok'):
        if provider in normalized:
            return provider
    return 'openai'


def require_api_key(value, provider):
    if not isinstance(value, str) or not value.strip():
        raise AICredentialError(f'Configure the {PROVIDERS[provider]} API key in System Settings.')
    return value.strip()


def model_credentials(model_name, system_setting, runtime_policy=None):
    """Use one provider's DB key or the credential bound to a tenant policy."""
    provider = model_provider(model_name)
    credentials = {f'{name}_api_key': None for name in PROVIDERS}
    if runtime_policy is not None:
        if provider != 'openai':
            raise AICredentialError('Lifetime AI currently supports OpenAI credentials only. Select an OpenAI model.')
        value = runtime_policy.get('api_key')
        if not isinstance(value, str) or not value.strip():
            raise AICredentialError('The customer AI credential is unavailable. Check AI settings and usage allowance.')
        key = value.strip()
    else:
        key = require_api_key(getattr(system_setting, f'{provider}_api_key', None), provider)
    credentials[f'{provider}_api_key'] = key
    credentials['strict_credentials'] = runtime_policy is not None
    return credentials
