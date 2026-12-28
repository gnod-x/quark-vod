"""Application resources injected at the HTTP boundary."""

from typing import Annotated

from fastapi import Depends, HTTPException, Request

from quark_vod.application.playback.coordinator import Playback


async def playback_for(request: Request) -> Playback:
    playback = getattr(request.app.state, "playback", None)
    if playback is None:
        raise HTTPException(status_code=503, detail="temporarily_unavailable")
    return playback


PlaybackDep = Annotated[Playback, Depends(playback_for)]
