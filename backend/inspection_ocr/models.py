"""Durable workflow snapshots, dispatch deadlines, and job transitions."""
from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import DeclarativeBase, mapped_column


class Base(DeclarativeBase):
    pass


class Job(Base):
    __tablename__ = "jobs"
    id = mapped_column(String(36), primary_key=True)
    status = mapped_column(String(20), nullable=False)
    stage = mapped_column(String(32), nullable=False)
    context = mapped_column(JSON, nullable=False)
    error = mapped_column(Text)
    dispatch_after = mapped_column(Float, index=True)


class JobEvent(Base):
    __tablename__ = "job_events"
    id = mapped_column(Integer, primary_key=True)
    job_id = mapped_column(ForeignKey("jobs.id"), nullable=False, index=True)
    status = mapped_column(String(20), nullable=False)
    stage = mapped_column(String(32), nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
