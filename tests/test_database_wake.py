"""A sleeping database delays a connection instead of failing it."""
import asyncpg
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from core import database as db

URL = "postgresql+asyncpg://u:p@localhost:1/x"


class Reached(Exception):
    pass


def _engine(monkeypatch, errors):
    calls = []

    async def connect(*args, **kwargs):
        calls.append(1)
        raise errors[min(len(calls), len(errors)) - 1]

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(db.asyncio, "sleep", no_wait)
    return db.wait_for_database(create_async_engine(URL)), calls


async def test_retries_until_the_database_answers(monkeypatch):
    engine, calls = _engine(monkeypatch, [
        ConnectionRefusedError(), asyncpg.exceptions.CannotConnectNowError("starting up"), Reached()])
    with pytest.raises(Reached):
        await engine.connect()
    assert len(calls) == 3


async def test_wrong_password_fails_at_once(monkeypatch):
    engine, calls = _engine(monkeypatch, [asyncpg.exceptions.InvalidPasswordError("no")])
    with pytest.raises(Exception):
        await engine.connect()
    assert len(calls) == 1


async def test_gives_up_when_it_never_wakes(monkeypatch):
    monkeypatch.setattr(db, "DB_WAKE_SECONDS", 0)
    engine, calls = _engine(monkeypatch, [ConnectionRefusedError()])
    with pytest.raises(ConnectionRefusedError):
        await engine.connect()
    assert len(calls) == 1
