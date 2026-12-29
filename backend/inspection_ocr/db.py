"""Create a SQLAlchemy engine per process, including forked RQ jobs."""
import os
from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from .config import database_url


@lru_cache
def _engine(url, pid):
    return create_engine(url, pool_pre_ping=True)


def session():
    return Session(_engine(database_url(), os.getpid()), expire_on_commit=False)
