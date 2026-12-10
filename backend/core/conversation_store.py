from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from .database import db

class ConversationStore:
    @staticmethod
    async def append_turn(
        session_id: str,
        role: str,
        content: Optional[str] = None,
        msg_id: Optional[str] = None,
        parent_id: Optional[str] = None,
        reasoning: Optional[str] = None,
        tool_calls: Optional[Any] = None,
        tool_call_id: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        model: Optional[str] = None,
        user_id: str = "zakk",
        source: str = "aria-ui",
        conversation_name: Optional[str] = None,
    ) -> int:
        now = datetime.now(timezone.utc)
        attachments_data = attachments or []

        async with db.pool.acquire() as conn:
            async with conn.transaction():
                # 1. Ensure parent conversation exists and update last_turn_at
                await conn.execute(
                    """
                    INSERT INTO public.conversations (
                        session_id, user_id, source, name, started_at, last_turn_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $5)
                    ON CONFLICT (session_id) DO UPDATE SET
                        last_turn_at = EXCLUDED.last_turn_at,
                        name = COALESCE(public.conversations.name, EXCLUDED.name);
                    """,
                    session_id, user_id, source, conversation_name, now
                )

                # 2. Compute next sequence number for this session
                next_seq = await conn.fetchval(
                    """
                    SELECT COALESCE(MAX(seq), 0) + 1
                    FROM public.conversation_turns
                    WHERE session_id = $1;
                    """,
                    session_id
                )

                # 3. Insert turn
                await conn.execute(
                    """
                    INSERT INTO public.conversation_turns (
                        session_id, seq, msg_id, parent_id, role, content,
                        reasoning, tool_calls, tool_call_id, attachments, model, created_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10::jsonb, $11, $12);
                    """,
                    session_id,
                    next_seq,
                    msg_id,
                    parent_id,
                    role,
                    content,
                    reasoning,
                    tool_calls,
                    tool_call_id,
                    attachments_data,
                    model,
                    now
                )
                return next_seq
            
    @staticmethod
    async def get_session_turns(session_id: str) -> List[Dict[str, Any]]:
        query = """
            SELECT seq, msg_id, parent_id, role, content, reasoning,
                   tool_calls, tool_call_id, attachments, model, created_at
            FROM public.conversation_turns
            WHERE session_id = $1
            ORDER BY seq ASC;
        """
        async with db.pool.acquire() as conn:
            rows = await conn.fetch(query, session_id)
            return [dict(row) for row in rows]

    @staticmethod
    async def list_conversations(user_id: str = "zakk", limit: int = 50) -> List[Dict[str, Any]]:
        query = """
            SELECT session_id, user_id, source, name, started_at, last_turn_at, metadata
            FROM public.conversations
            WHERE user_id = $1
            ORDER BY last_turn_at DESC NULLS LAST
            LIMIT $2;
        """
        async with db.pool.acquire() as conn:
            rows = await conn.fetch(query, user_id, limit)
            return [dict(row) for row in rows]
