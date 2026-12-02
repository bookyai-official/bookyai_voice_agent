from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Optional
from pathlib import Path

class Settings(BaseSettings):
    PROJECT_NAME: str = "Booky Voice Agent"
    
    # DB settings (We default to a postgresql URL, can be overridden by .env)
    DATABASE_URL: str
    
    # Twilio Setings
    TWILIO_ACCOUNT_SID: Optional[str] = None
    TWILIO_AUTH_TOKEN: Optional[str] = None
    TWILIO_PHONE_NUMBER: Optional[str] = None

    # Private billing bridge; model-provider keys are stored in SystemSetting.
    BOOKY_BILLING_BASE_URL: str = ''
    AI_RUNTIME_TOKEN: str = ''

    # Pinecone (RAG vector store)
    PINECONE_API_KEY: Optional[str] = None
    PINECONE_INDEX_NAME: str = "booky-rag"
    
    # Internal auth simple token (for basic CRUD protection)
    API_SECRET_TOKEN: str

    # Facebook Settings
    FB_VERIFY_TOKEN: str = ''
    FB_APP_ID: str = ''
    FB_APP_SECRET: str = ''
    META_WEBHOOK_VERIFY_TOKEN: str = 'admin'
    META_GRAPH_API_VERSION: str = 'v27.0'
    META_CREDENTIAL_ENCRYPTION_KEYS: str = ''
    META_WORKER_CONCURRENCY: int = 4

    # CORS settings
    ALLOWED_ORIGINS: list[str] = [
        "https://booky-ai.com",
        "https://www.booky-ai.com",
        "https://bookyai.co.uk",
        "https://www.bookyai.co.uk",
        "https://staging.booky-ai.com",
        "https://staging.bookyai.co.uk",
        "https://agent.booky-ai.com",
        "http://localhost",
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:8000",
        "http://127.0.0.1",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:8000",
        "http://localhost:8001",
        "http://127.0.0.1:8001",
        "https://c973-223-123-85-194.ngrok-free.app",
        'https://1aa3-223-123-85-194.ngrok-free.app',
        'https://63af-223-123-86-194.ngrok-free.app',
        
    ]

    model_config = SettingsConfigDict(env_file=Path(__file__).resolve().parent.parent / ".env", env_file_encoding="utf-8", extra="ignore")

settings = Settings()
