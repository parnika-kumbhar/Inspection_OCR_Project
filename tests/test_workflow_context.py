from pathlib import Path
import unittest

from pydantic import ValidationError

from inspection_ocr.schemas import BoundingBox, WorkflowContext

FIXTURE = Path(__file__).parent / "fixtures" / "workflow_context.json"


class WorkflowContextTest(unittest.TestCase):
    def setUp(self):
        self.context = WorkflowContext.model_validate_json(FIXTURE.read_text(encoding="utf-8"))

    def test_fixture_round_trips_and_uses_canonical_keys(self):
        restored = WorkflowContext.model_validate_json(self.context.model_dump_json())
        self.assertEqual(restored, self.context)
        self.assertIn(1, restored.pages)
        self.assertEqual(restored.fields["item-7-sample-1"].cell, "J15")
        self.assertIsNone(restored.candidates["ocr-p1-t0-r6-c8"].confidence)

    def test_unknown_fields_and_broken_references_are_rejected(self):
        content = self.context.model_dump()
        with self.assertRaises(ValidationError):
            WorkflowContext.model_validate({**content, "ocrData": {}})
        content["candidates"].clear()
        with self.assertRaises(ValidationError):
            WorkflowContext.model_validate(content)

    def test_jobs_have_separate_stage_collections(self):
        data = self.context.model_dump(include={"source_ref", "template", "job_id"})
        first = WorkflowContext.model_validate(data)
        second = WorkflowContext.model_validate({**data, "job_id": "835b8d80-4bc4-482d-9ab2-e56540881262"})
        first.pages.update(self.context.pages)
        self.assertFalse(second.pages)

    def test_unresolved_proposal_does_not_set_a_final_value(self):
        key = "item-7-sample-1"
        self.assertEqual(self.context.fallback_readings[key].raw_text, "104.80")
        self.assertEqual(self.context.verification[key].status, "needs_review")
        self.assertIsNone(self.context.verification[key].value)
        self.assertNotIn(key, self.context.review_decisions)

    def test_reversed_bounds_are_rejected(self):
        with self.assertRaises(ValidationError):
            BoundingBox(x0=0.8, y0=0.1, x1=0.2, y1=0.3)


if __name__ == "__main__":
    unittest.main()
