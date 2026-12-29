"""Run schema migrations against the configured database."""
from alembic import context
from sqlalchemy import create_engine

from inspection_ocr.config import database_url
from inspection_ocr.models import Base

with create_engine(database_url()).connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
