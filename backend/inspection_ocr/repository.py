"""Commit the workflow snapshot and its externally visible state together."""
from .models import JobEvent


def transition(db, job, ctx, status, stage, error=None):
    ctx.status = status
    ctx.active_stage = stage
    ctx.revision += 1
    job.status = status
    job.stage = stage.value
    job.error = error
    job.context = ctx.model_dump(mode="json")
    if status == "queued":
        job.dispatch_after = 0
    elif status != "processing":
        job.dispatch_after = None
    db.flush()
    db.add(JobEvent(job_id=job.id, stage=job.stage, status=status))


def pending_review(ctx):
    pending = {}
    for key, field in ctx.fields.items():
        verification = ctx.verification.get(key)
        decision = ctx.review_decisions.get(key)
        result = ctx.rule_results.get(key)
        unresolved = verification is None or verification.status == "needs_review" or field.mapping_status != "mapped"
        if (result and result.status == "incomplete") or (
            unresolved and (decision is None or decision.status == "unresolved")
        ):
            pending[key] = {"mapping": field, "verification": verification}
    return pending
