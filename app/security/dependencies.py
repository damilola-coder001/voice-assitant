from typing import List, Optional
from fastapi import Depends, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database import get_db
from app.models.user import RoleEnum, User, UserVoicePreference
from app.schemas.auth import TokenPayload
from app.security.tokens import decode_token

# Bearer authentication scheme (auto_error=False allows WebSocket query param fallback)
security = HTTPBearer(auto_error=False)

GUEST_EMAIL_DOMAIN = "guest.nore.ai"

def get_fallback_guest_user() -> User:
    """In-memory guest used only while the database is unreachable. Id 0 belongs to no account."""
    pref = UserVoicePreference(
        user_id=0,
        preferred_voice_id=settings.ELEVENLABS_DEFAULT_VOICE_ID,
        preferred_model_id=settings.ELEVENLABS_DEFAULT_MODEL_ID,
        preferred_voice_name="Roger",
        # Column defaults only apply on INSERT; this object is never persisted, so set them here.
        stability=0.5,
        similarity_boost=0.75,
        style=0.0,
        use_speaker_boost=True,
        speed=1.0,
        auto_speak=True,
        active_persona_id="executive",
        assistant_name="NORE",
        tone="balanced",
        formality="professional",
        response_style="adaptive",
        preferred_language="en",
        tech_interests="ai_ml,software_dev,cybersecurity",
        tech_explanation_level="intermediate",
        tech_briefing_topics="all",
        tech_summary_style="balanced",
    )
    return User(
        id=0,
        email=f"offline@{GUEST_EMAIL_DOMAIN}",
        hashed_password="",
        full_name="Guest",
        role=RoleEnum.USER,
        status="active",
        is_active=True,
        daily_character_quota=0,
        token_version=1,
        voice_preference=pref,
    )

def is_guest_email(email: str) -> bool:
    return email.endswith(f"@{GUEST_EMAIL_DOMAIN}")

async def load_token_user(db: AsyncSession, payload: TokenPayload) -> Optional[User]:
    """
    Find the account a verified token was issued for.
    Email must match too: ids repeat across short-lived serverless databases, so an id
    alone could resolve to someone else. A guest missing from this database is created.
    """
    query = select(User).where(User.email == payload.email).options(selectinload(User.voice_preference))
    user = (await db.execute(query)).scalar_one_or_none()
    guest = is_guest_email(payload.email)

    if not user and guest:
        # shortcut: guest rows are never cleaned up, add a purge job when the table gets large.
        db.add(User(
            email=payload.email,
            hashed_password="!",  # not a valid hash: guests cannot log in with a password
            full_name="Guest",
            role=RoleEnum.USER,
            status="active",
            is_active=True,
            daily_character_quota=settings.GUEST_DAILY_CHARACTER_QUOTA,
            token_version=1,
            voice_preference=UserVoicePreference(
                preferred_voice_id=settings.ELEVENLABS_DEFAULT_VOICE_ID,
                preferred_model_id=settings.ELEVENLABS_DEFAULT_MODEL_ID,
                preferred_voice_name="Roger",
            ),
        ))
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()  # a parallel request created the same guest
        user = (await db.execute(query)).scalar_one_or_none()

    if user and not guest and str(user.id) != payload.sub:
        return None
    return user

async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(security),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Validate Bearer JWT token and return active User instance."""
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authorization token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = decode_token(credentials.credentials, expected_type="access")
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired access token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        user = await load_token_user(db, payload)
    except Exception:
        # Guests can keep chatting while the database is down; accounts cannot be verified.
        if is_guest_email(payload.email):
            return get_fallback_guest_user()
        user = None

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User no longer exists",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Check session revocation / token invalidation
    if payload.token_version != user.token_version:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been revoked or invalidated. Please log in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active or user.status == "suspended":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is suspended or deactivated",
        )

    return user

def require_role(allowed_roles: List[RoleEnum]):
    """RBAC Route Guard checking if current user has one of allowed roles."""
    async def role_checker(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied. Requires one of roles: {[r.value for r in allowed_roles]}",
            )
        return current_user

    return role_checker

# Predefined role dependencies
require_owner = require_role([RoleEnum.OWNER])
require_admin_or_owner = require_role([RoleEnum.OWNER, RoleEnum.ADMIN])
require_admin = require_role([RoleEnum.OWNER, RoleEnum.ADMIN])  # Owner has administrative supervision
require_authenticated = get_current_user
