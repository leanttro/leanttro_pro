"""Charlie’s English — módulo independente acoplado ao FastAPI do Prospector.

Este módulo evita importar funções ou tabelas do Prospector. Redis e Baileys são
consumidos por configuração, para facilitar a extração futura do produto.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import redis.asyncio as redis
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

router = APIRouter(tags=["Charlie's English"])

CHARLIE_DB_PATH = os.getenv("CHARLIE_DB_PATH", "/data/charlie.sqlite")
CHARLIE_REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379")
CHARLIE_REDIS_PREFIX = os.getenv("CHARLIE_REDIS_PREFIX", "charlie:")
CHARLIE_BAILEYS_URL = os.getenv("BAILEYS_URL", "http://baileys:3000").rstrip("/")
TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "painel_charlie.html"


def get_charlie_db() -> sqlite3.Connection:
    """Abre exclusivamente o banco do Charlie; nunca usa /data/db.sqlite."""
    Path(CHARLIE_DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(CHARLIE_DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=20000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_charlie_db() -> None:
    conn = get_charlie_db()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS charlie_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                character_name TEXT NOT NULL DEFAULT 'Charlie',
                personality TEXT NOT NULL DEFAULT 'Amigável, bem-humorado e encorajador.',
                language_mode TEXT NOT NULL DEFAULT 'adaptativo',
                proactive_enabled INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS charlie_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                description TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT OR IGNORE INTO charlie_settings (id) VALUES (1);
            """
        )
        conn.commit()
    finally:
        conn.close()


@router.get("/charlie", response_class=HTMLResponse, include_in_schema=False)
@router.get("/charlie/", response_class=HTMLResponse, include_in_schema=False)
async def charlie_panel() -> HTMLResponse:
    if not TEMPLATE_PATH.is_file():
        raise HTTPException(status_code=500, detail="Painel do Charlie não encontrado no pacote da aplicação.")
    return HTMLResponse(TEMPLATE_PATH.read_text(encoding="utf-8"))


@router.get("/charlie/api/health")
async def charlie_health() -> dict[str, Any]:
    """Verificação local do módulo; não altera serviços externos."""
    try:
        init_charlie_db()
        return {"ok": True, "module": "charlies-english", "database": "ready"}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Banco do Charlie indisponível: {exc}")


@router.get("/charlie/api/status")
async def charlie_status() -> dict[str, Any]:
    """Diagnóstico não destrutivo das dependências compartilhadas."""
    init_charlie_db()
    result: dict[str, Any] = {
        "module": "online",
        "database": "ready",
        "redis": "not_checked",
        "baileys": "not_checked",
    }

    redis_client = None
    try:
        redis_client = redis.from_url(CHARLIE_REDIS_URL, socket_connect_timeout=2, socket_timeout=2)
        await redis_client.ping()
        result["redis"] = "connected"
    except Exception:
        result["redis"] = "unavailable"
    finally:
        if redis_client is not None:
            await redis_client.aclose()

    try:
        async with httpx.AsyncClient(timeout=3) as client:
            response = await client.get(f"{CHARLIE_BAILEYS_URL}/status")
        result["baileys"] = "connected" if response.is_success else "unavailable"
    except Exception:
        result["baileys"] = "unavailable"

    return result


@router.get("/charlie/api/settings")
async def charlie_get_settings() -> dict[str, Any]:
    init_charlie_db()
    conn = get_charlie_db()
    try:
        row = conn.execute("SELECT * FROM charlie_settings WHERE id = 1").fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()
