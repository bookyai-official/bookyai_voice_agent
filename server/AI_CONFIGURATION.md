# Voice-server AI configuration

Platform model names and provider API keys come from Django's singleton
`core.SystemSetting` row, mapped to `core_systemsetting` in the shared database.
Configure OpenAI, Gemini, Grok, and DeepSeek keys in **Admin → System Settings**.
The voice server does not use `.env` model-provider keys or SDK environment fallbacks.
A missing selected-provider key produces a configuration error; keys are never
substituted across providers.

This applies to chat/SMS agents, browser and telephone voice calls, call summaries,
voice previews, and knowledge-base embeddings. New agent sessions and summary/preview
requests read the current database row. Embedding clients are replaced when the stored
key changes, and removing a key disables its cached client. Active calls retain the
credential with which their provider session was opened.

Lifetime/BYOK requests continue to use the tenant-specific model and credential
returned by the private Django billing bridge, including reservation-bound credentials.
These do not enter the shared platform embedding cache or fall back to platform keys.

Keep database, internal authentication, billing-bridge, Twilio, Meta, and Pinecone
configuration in the server environment. These are separate from model-provider keys.
No schema migration is required. Restart/redeploy the voice server to load this change.
