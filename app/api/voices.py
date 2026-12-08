import logging
from typing import Any, Dict, List
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User
from app.schemas.voice import VoiceCatalogItem, VoicePreviewRequest
from app.security.dependencies import get_current_user
from app.security.rate_limiter import check_voice_call, client_ip
from app.services.elevenlabs import elevenlabs_service
from app.services.usage_tracker import usage_tracker

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/voices", tags=["Voices"])

@router.get("", response_model=List[VoiceCatalogItem])
async def list_voices(current_user: User = Depends(get_current_user)):
    """Return available ElevenLabs voices with fallback catalog."""
    voices = await elevenlabs_service.get_voices()
    return voices

@router.get("/models")
async def list_models(current_user: User = Depends(get_current_user)):
    """Return available ElevenLabs synthesis models."""
    models = await elevenlabs_service.get_models()
    return models

@router.post("/preview")
async def preview_voice(
    data: VoicePreviewRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Generate a quick voice audio sample for voice selection in UI."""
    check_voice_call(request, "preview")
    text = data.text or "Hello! I am NORE, ready to be your voice assistant."
    usage = await usage_tracker.reserve(db, current_user, client_ip(request), "preview", len(text), data.voice_id)
    if not usage:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Daily voice quota reached.")
    try:
        audio_bytes = await elevenlabs_service.text_to_speech_bytes(
            text=text,
            voice_id=data.voice_id,
        )
        return Response(content=audio_bytes, media_type="audio/mpeg")
    except Exception as e:
        await usage_tracker.finish(db, usage, 0, 500)
        logger.error(f"Voice preview failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to play a voice preview right now. Please try again shortly.",
        )
