from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import create_access_token, current_user, hash_password, verify_password
from .config import settings
from .db import Base, engine, get_db
from .models import AppUpdate, Favorite, Track, User
from .schemas import ProfileUpdate, Token, TrackCreate, TrackOut, UpdateOut, UserCreate, UserOut

Base.metadata.create_all(bind=engine)
app = FastAPI(title=settings.app_name, version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origin_list or ["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])


@app.get("/health")
def health():
    return {"status": "ok", "service": "flowly-api", "downloads_enabled": settings.downloads_enabled}


@app.post("/api/v1/auth/register", response_model=UserOut, status_code=201)
def register(data: UserCreate, db: Session = Depends(get_db)):
    if db.scalar(select(User).where((User.email == data.email) | (User.username == data.username))):
        raise HTTPException(409, "Email or username already exists")
    user = User(email=data.email, username=data.username, password_hash=hash_password(data.password))
    db.add(user); db.commit(); db.refresh(user)
    return user


@app.post("/api/v1/auth/login", response_model=Token)
def login(form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == form.username))
    if not user or not verify_password(form.password, user.password_hash):
        raise HTTPException(401, "Incorrect email or password", headers={"WWW-Authenticate": "Bearer"})
    return Token(access_token=create_access_token(user.id))


@app.get("/api/v1/me", response_model=UserOut)
def me(user: User = Depends(current_user)):
    return user


@app.patch("/api/v1/me", response_model=UserOut)
def update_me(data: ProfileUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    values = data.model_dump(exclude_unset=True)
    if "username" in values:
        existing = db.scalar(select(User).where(User.username == values["username"], User.id != user.id))
        if existing:
            raise HTTPException(409, "Username already exists")
    for key, value in values.items():
        setattr(user, key, value)
    db.commit(); db.refresh(user)
    return user


@app.get("/api/v1/tracks", response_model=list[TrackOut])
def tracks(db: Session = Depends(get_db)):
    return list(db.scalars(select(Track).where(Track.is_published.is_(True)).order_by(Track.created_at.desc())))


@app.post("/api/v1/tracks", response_model=TrackOut, status_code=201)
def create_track(data: TrackCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    # Authentication is required; administrative authorization can be added before production publishing.
    track = Track(**data.model_dump())
    db.add(track); db.commit(); db.refresh(track)
    return track


@app.post("/api/v1/tracks/{track_id}/favorite")
def favorite(track_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not db.get(Track, track_id):
        raise HTTPException(404, "Track not found")
    fav = db.scalar(select(Favorite).where(Favorite.user_id == user.id, Favorite.track_id == track_id))
    if fav:
        db.delete(fav); liked = False
    else:
        db.add(Favorite(user_id=user.id, track_id=track_id)); liked = True
    db.commit()
    return {"liked": liked}


@app.get("/api/v1/me/favorites", response_model=list[TrackOut])
def favorites(user: User = Depends(current_user), db: Session = Depends(get_db)):
    query = select(Track).join(Favorite, Favorite.track_id == Track.id).where(Favorite.user_id == user.id).order_by(Track.created_at.desc())
    return list(db.scalars(query))


@app.get("/api/v1/updates/latest", response_model=UpdateOut | None)
def latest_update(db: Session = Depends(get_db)):
    return db.scalar(select(AppUpdate).order_by(AppUpdate.created_at.desc()).limit(1))


@app.get("/api/v1/tracks/{track_id}/download")
def download(track_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not db.get(Track, track_id):
        raise HTTPException(404, "Track not found")
    if not settings.downloads_enabled:
        raise HTTPException(status_code=503, detail="Downloads are temporarily disabled until FlowLy storage is ready")
    raise HTTPException(status_code=501, detail="Download storage is not configured")
