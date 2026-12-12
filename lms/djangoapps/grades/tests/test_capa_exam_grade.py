"""Accepted CAPA responses retain their sitting across deferred event delivery."""

from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from opaque_keys.edx.keys import UsageKey
from xblock.fields import Score

from lms.djangoapps.grades import capa_exam_grade
from lms.djangoapps.grades.exam_attempt_grades import ExamAttemptScope
from xmodule.capa_block import GRADING_METHOD


class CapaExamGradeTest(SimpleTestCase):
    def setUp(self):
        super().setUp()
        key = UsageKey.from_string('ccx-block-v1:org+exam+run+ccx@1+type@problem+block@question')
        self.block = SimpleNamespace(
            location=key, attempts=0, grading_method=GRADING_METHOD.LAST_SCORE,
            lcp=SimpleNamespace(is_queued=lambda: False, responders={}),
            last_submission_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        subsection = key.course_key.make_usage_key('sequential', 'final')
        self.first = ExamAttemptScope(str(key.course_key), str(subsection), 3, 10)
        self.second = ExamAttemptScope(self.first.course_id, self.first.block_id, 3, 11)

    @contextmanager
    def recorded_events(self, versions):
        pending = []

        def defer(callback, **_kwargs):
            pending.append(callback)

        with (
            patch.object(capa_exam_grade.StudentModule.objects, 'filter') as modules,
            patch.object(capa_exam_grade.StudentModuleHistory, 'request_history_id', side_effect=versions),
            patch.object(capa_exam_grade.transaction, 'on_commit', side_effect=defer),
            patch.object(capa_exam_grade, 'emit_exam_attempt_grade') as emit,
            self.settings(FEATURES={'ENABLE_CSMH_EXTENDED': False}),
        ):
            modules.return_value.values_list.return_value.first.return_value = 22
            yield pending, emit

    def test_late_delivery_uses_original_sitting_and_source_version(self):
        with self.recorded_events([101, 109]) as (pending, emit):
            for scope, points in ((self.first, 60), (self.second, 80)):
                with capa_exam_grade.capture_capa_result(scope, self.block):
                    self.block.attempts += 1
                    self.block.score = Score(points, 100)

            pending[1]()
            pending[0]()
            self.assertEqual(
                [(call.args[0].attempt_id, call.args[1], call.args[2], call.args[4]) for call in emit.call_args_list],
                [(11, 80, 100, 109), (10, 60, 100, 101)],
            )

    def test_requires_an_accepted_synchronous_response_and_its_persisted_version(self):
        with self.recorded_events([None]) as (pending, _):
            with capa_exam_grade.capture_capa_result(self.first, self.block):
                pass  # The LMS rejected the response.
            with capa_exam_grade.capture_capa_result(self.first, self.block):
                self.block.attempts += 1  # The request wrote no native history.
            self.block.lcp.is_queued = lambda: True
            with capa_exam_grade.capture_capa_result(self.first, self.block):
                self.block.attempts += 1
            self.assertEqual(pending, [])

    def test_external_or_cross_response_grading_is_left_pending(self):
        with self.recorded_events([]) as (pending, _):
            self.block.lcp.responders = {'code': SimpleNamespace(update_score=lambda: None)}
            with capa_exam_grade.capture_capa_result(self.first, self.block):
                self.block.attempts += 1
            self.block.lcp.responders = {}
            self.block.grading_method = GRADING_METHOD.HIGHEST_SCORE
            with capa_exam_grade.capture_capa_result(self.first, self.block):
                self.block.attempts += 1
            self.assertEqual(pending, [])
