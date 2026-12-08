"""Fixtures for tests that need the real Postgres from docker-compose."""

import os
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.api.deps import get_file_store, get_session_factory, get_today
from app.core.database import get_database_status, get_db, get_engine
from app.main import create_app
from app.repositories.skills import upsert_taxonomy
from app.services.nlp.loader import ModelLoader
from app.services.nlp.taxonomy import get_taxonomy
from app.services.storage import FileStore
from tests.fakes import FakeEncoder
from tests.samples import AS_OF

BACKEND_DIR = Path(__file__).resolve().parents[2]
NO_DATABASE = "Postgres is not reachable; start it with: docker compose up -d --wait db"


def require_postgres() -> None:
    """Skip a test that needs Postgres when it isn't running, except in CI (which sets
    CI=true and starts one): there a missing database must fail, not pass by skipping."""
    if get_database_status().reachable:
        return
    if os.environ.get("CI"):
        pytest.fail(NO_DATABASE)
    pytest.skip(NO_DATABASE)


@pytest.fixture(scope="session")
def migrated_engine() -> Engine:
    """Skip if Postgres is down; otherwise bring the schema to the latest migration once."""
    require_postgres()
    command.upgrade(Config(str(BACKEND_DIR / "alembic.ini")), "head")
    return get_engine()


@pytest.fixture
def db_session(migrated_engine: Engine) -> Iterator[Session]:
    """A session inside a transaction that is always rolled back.

    Nothing a test writes survives, so tests can't affect each other or your dev data.
    `join_transaction_mode="create_savepoint"` lets a test call session.rollback()
    (e.g. after an expected IntegrityError) without ending the outer transaction.
    """
    with migrated_engine.connect() as connection:
        transaction = connection.begin()
        session = Session(bind=connection, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()


def make_api_app(session: Session, loader: ModelLoader | None = None) -> FastAPI:
    """The real app on the test's rolled-back session, with the fake encoder.

    "Present" in a resume means the samples' date (ground_truth.json's as_of), not the
    real one, so scores don't drift with the calendar.
    """
    app = create_app()
    app.dependency_overrides[get_today] = lambda: lambda: AS_OF

    def request_session() -> Iterator[Session]:
        try:
            yield session
        finally:
            # Like closing a request's own session: whatever a failed request left
            # uncommitted is discarded (only back to the last commit's savepoint).
            session.rollback()

    app.dependency_overrides[get_db] = request_session
    app.state.model_loader = loader or ModelLoader(FakeEncoder)
    app.state.resume_unfinished_batches = False
    return app


@pytest.fixture
def seeded_session(db_session: Session) -> Session:
    """The taxonomy inside the test's transaction: a fresh CI database has none.

    Committed (only a savepoint, see db_session), or the rollback at the end of the
    first request that doesn't commit would take it away again.
    """
    upsert_taxonomy(db_session, get_taxonomy())
    db_session.commit()
    return db_session


@pytest.fixture
def api(seeded_session: Session) -> Iterator[TestClient]:
    """A client for the real API whose writes all roll back after the test.

    Routes call session.commit(); with join_transaction_mode="create_savepoint"
    that only releases a savepoint inside the test's outer transaction.
    """
    app = make_api_app(seeded_session)
    with TestClient(app) as client:
        app.state.model_loader.wait(timeout=5)
        yield client


@pytest.fixture
def store(tmp_path: Path) -> FileStore:
    """Uploaded files go to a temporary folder."""
    return FileStore(tmp_path / "uploads")


def wire(app: FastAPI, session: Session, store: FileStore) -> FastAPI:
    """Point uploads and background work at the test's store and session."""
    app.dependency_overrides[get_file_store] = lambda: store
    # Background work opens "its own" sessions: here, the test's session, never closed.
    app.dependency_overrides[get_session_factory] = lambda: lambda: nullcontext(session)
    return app
