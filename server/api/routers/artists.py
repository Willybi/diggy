from database import get_db
from dependencies import get_current_user, get_current_user_optional
from dependencies import uid as _uid
from fastapi import APIRouter, Depends, HTTPException, Query
from models import User
from schemas import (
    ArtistConnectionOut,
    ArtistDetailOut,
    ArtistListResponse,
    FollowStateResponse,
    RandomTrackResponse,
)
from services import artist_service, following_service, genre_canonical_service
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/artists", tags=["artists"])


@router.get("/", response_model=ArtistListResponse)
async def list_artists(
    sort: str = Query("catalog", pattern="^(catalog|lib|liked|disliked|alpha)$"),
    family: str | None = Query(None, max_length=100),
    genre: str | None = Query(None, max_length=100),
    q: str | None = Query(None, max_length=200),
    no_deezer: bool = False,
    dormant: bool = False,
    followed: bool = False,
    ids: str | None = Query(None, max_length=500),
    limit: int = Query(24, ge=1, le=100),
    offset: int = Query(0, ge=0),
    genre_family: str | None = Query(None, max_length=200),
    include_other: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user_optional),
):
    """Artist listing. ``family`` is the historical PILLAR filter (house/techno/
    …/autres, from the raw genres) and stays as is; the C16 canonical family
    filter is therefore ``genre_family`` (CSV of family keys, unknown → 400).
    ``include_other`` (default false) hides « mostly Autre » artists; a
    ``genre_family`` containing ``other`` is worth ``include_other=true``."""
    try:
        families = genre_canonical_service.parse_family_csv(genre_family)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return await artist_service.list_artists(
        db, _uid(user),
        sort=sort, family=family, genre=genre, q=q, no_deezer=no_deezer,
        followed=followed, ids=ids, limit=limit, offset=offset, dormant=dormant,
        genre_family=families, include_other=include_other,
    )


@router.get("/random-track", response_model=RandomTrackResponse)
async def random_artist_track(
    artist_id: int = Query(...),
    exclude: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user_optional),
):
    """Return a random previewable catalog entry for the given artist."""
    try:
        return await artist_service.random_track(db, artist_id, exclude, _uid(user))
    except LookupError as e:
        raise HTTPException(404, str(e))


@router.get("/{artist_id}/connections", response_model=list[ArtistConnectionOut])
async def get_artist_connections(
    artist_id: int,
    limit: int = Query(20, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
):
    from services import artist_connection_service

    try:
        return await artist_connection_service.get_connections(
            db, artist_id, limit=limit,
        )
    except LookupError as e:
        raise HTTPException(404, str(e))


@router.get("/{artist_id}", response_model=ArtistDetailOut)
async def get_artist_detail(
    artist_id: int,
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user_optional),
):
    try:
        return await artist_service.get_detail(db, artist_id, _uid(user))
    except LookupError as e:
        raise HTTPException(404, str(e))


@router.post("/{artist_id}/follow", response_model=FollowStateResponse)
async def follow_artist(
    artist_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        await following_service.follow_artist(db, user.id, artist_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    return FollowStateResponse(following=True)


@router.delete("/{artist_id}/follow", response_model=FollowStateResponse)
async def unfollow_artist(
    artist_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        await following_service.unfollow_artist(db, user.id, artist_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    return FollowStateResponse(following=False)
