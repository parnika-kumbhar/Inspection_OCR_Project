"""Processing stages for the inspection report workflow."""


class StageError(Exception):
    """A stage failure with a message suitable for the job status endpoint."""
