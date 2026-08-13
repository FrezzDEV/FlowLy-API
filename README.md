# FlowLy API

Private backend for FlowLy: users, profiles, tracks, favorites and app update metadata.

## Stack
- FastAPI
- SQLAlchemy
- PostgreSQL in production (SQLite is supported for local development)
- JWT authentication
- Argon2 password hashing

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload
```

API docs: `/docs`

## Environment

See `.env.example`. Never commit production secrets, database passwords, JWT keys, or tokens.

## Download API

Track downloads are intentionally **disabled** until the FlowLy download server/storage is ready. The endpoint returns HTTP `503` rather than redirecting users to an external website.
