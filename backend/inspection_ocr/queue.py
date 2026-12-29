"""Hand durable database work to Redis/RQ and recover lost deliveries."""
import os
import time

from redis import Redis
from rq import Queue
from rq.job import JobStatus
from sqlalchemy import select

from .config import REDIS_URL
from .db import session
from .models import Job


def dispatch_due():
    queue = Queue("inspection", connection=Redis.from_url(
        REDIS_URL, socket_connect_timeout=2, socket_timeout=2
    ))
    try:
        with session() as db, db.begin():
            jobs = db.scalars(select(Job).where(Job.dispatch_after <= time.time())
                              .order_by(Job.dispatch_after).limit(32).with_for_update(skip_locked=True))
            for job in jobs:
                # A stable delivery ID also covers losing the DB commit after enqueue.
                ticket = f"inspection-{job.id}-{job.context['revision']}"
                delivery = queue.fetch_job(ticket)
                if delivery is None or delivery.get_status() not in (JobStatus.QUEUED, JobStatus.STARTED):
                    queue.enqueue("inspection_ocr.worker.run_job", job.id, job_id=ticket,
                                  job_timeout=int(os.getenv("OCR_JOB_TIMEOUT", "3600")), result_ttl=60, failure_ttl=3600)
                job.dispatch_after = time.time() + 60
    finally:
        queue.connection.close()
