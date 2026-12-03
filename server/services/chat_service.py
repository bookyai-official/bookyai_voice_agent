"""
ChatService — Unified conversation session management.

Provides helpers to:
1. Find or create a Chat session (by phone_number or session_key)
2. Save user/assistant messages to the DB
"""

import logging
from sqlalchemy.future import select
from core.database import AsyncSessionLocal
from models.conversation import Chat, Message

logger = logging.getLogger(__name__)

class ChatServiceError(Exception):
    """Raised when the ChatService encounters a non-recoverable error."""
    pass

async def get_or_create_chat(
    business_id: int | str,
    phone_number: str | None = None,
    session_key: str | None = None,
    fb_psid: str | None = None,
    ig_sid: str | None = None,
    wa_id: str | None = None,
    meta_app_id: str = '',
    meta_account_id: str = '',
    meta_identity_kind: str = '',
    profile_name: str = '',
    profile_username: str = '',
) -> Chat:
    """
    Find an existing Chat or create a new one.

    Lookup priority:
    - SMS/Voice channel: by business_id + phone_number
    - Widget channel: by business_id + session_key
    - Facebook Messenger: by business_id + fb_psid
    - Instagram: by business_id + ig_sid
    - WhatsApp: by business_id + wa_id
    """
    # Ensure business_id is a string to match PostgreSQL VARCHAR column
    business_id = str(business_id)
    if fb_psid or ig_sid:
        expected_kind = 'messenger_page' if fb_psid else 'instagram_unified'
        if not meta_app_id or not meta_account_id or meta_identity_kind != expected_kind or (fb_psid and ig_sid):
            raise ChatServiceError('Meta conversations require app, recipient account, and channel identity.')

    async with AsyncSessionLocal() as db:

        query = select(Chat).where(Chat.business_id == business_id, Chat.is_active == True)

        if phone_number:
            query = query.where(Chat.phone_number == phone_number)
        elif session_key:
            query = query.where(Chat.session_key == session_key)
        elif fb_psid:
            query = query.where(Chat.fb_psid == fb_psid, Chat.meta_app_id == meta_app_id,
                                Chat.meta_account_id == meta_account_id, Chat.meta_identity_kind == meta_identity_kind)
        elif ig_sid:
            query = query.where(Chat.ig_sid == ig_sid, Chat.meta_app_id == meta_app_id,
                                Chat.meta_account_id == meta_account_id, Chat.meta_identity_kind == meta_identity_kind)
        elif wa_id:
            query = query.where(Chat.wa_id == wa_id)
        else:
            raise ChatServiceError("Either phone_number, session_key, fb_psid, ig_sid, or wa_id is required")

        result = await db.execute(query)
        chat = result.scalar_one_or_none()

        if chat:
            changed = False
            for field, value in (('profile_name', profile_name), ('profile_username', profile_username)):
                if isinstance(value, str) and value.strip():
                    normalized = value.strip().lstrip('@') if field == 'profile_username' else value.strip()
                    if normalized and normalized[:255] != getattr(chat, field):
                        setattr(chat, field, normalized[:255])
                        changed = True
            if changed:
                await db.commit()
                await db.refresh(chat)
            return chat

        # Create new chat
        chat = Chat(
            business_id=business_id,
            phone_number=phone_number,
            session_key=session_key,
            fb_psid=fb_psid,
            ig_sid=ig_sid,
            wa_id=wa_id,
            profile_name=profile_name.strip()[:255] if isinstance(profile_name, str) else '',
            profile_username=profile_username.strip().lstrip('@')[:255] if isinstance(profile_username, str) else '',
            meta_app_id=meta_app_id, meta_account_id=meta_account_id, meta_identity_kind=meta_identity_kind,
        )
        db.add(chat)
        await db.commit()
        await db.refresh(chat)
        logger.info(
            "[CHAT SERVICE] Created new Chat id=%d (business=%s, %s)",
            chat.id, business_id,
            f"phone={phone_number}" if phone_number else (
                f"fb_psid={fb_psid}" if fb_psid else (
                    f"ig_sid={ig_sid}" if ig_sid else (
                        f"wa_id={wa_id}" if wa_id else f"session={session_key}"
                    )
                )
            ),
        )
        return chat

async def save_message(chat_id: int, role: str, content: str, tool_calls=None) -> Message:
    """Save a message turn (user, assistant, tool_call, error) to the DB."""
    async with AsyncSessionLocal() as db:
        msg = Message(chat_id=chat_id, role=role, content=content, tool_calls=tool_calls or [])
        db.add(msg)
        await db.commit()
        await db.refresh(msg)
        return msg
