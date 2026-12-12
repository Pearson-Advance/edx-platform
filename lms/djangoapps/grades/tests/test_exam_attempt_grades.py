"""Per-sitting grades from the individual Open Assessment submissions API."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils.timezone import now
from edx_proctoring.models import ProctoredExam, ProctoredExamStudentAttempt
from edx_proctoring.signals import exam_attempt_status_signal
from opaque_keys.edx.keys import UsageKey
from submissions import api
from submissions.errors import SubmissionNotFoundError
from submissions.models import Score, Submission

from common.djangoapps.student.models import anonymous_id_for_user
from common.djangoapps.util.date_utils import to_timestamp
from lms.djangoapps.courseware.models import StudentModule
from lms.djangoapps.grades.exam_attempt_grades import record_submission_score
from lms.djangoapps.grades.subsection_grade_factory import SubsectionGradeFactory
from lms.djangoapps.grades.tasks import _has_db_updated_with_new_score
from lms.djangoapps.grades.models import ExamAttemptSubmission


class ExamAttemptGradeTest(TestCase):
    """Use real persisted exam sittings, submission UUIDs and score revisions."""

    def setUp(self):
        super().setUp()
        self.user = get_user_model()(username='native-final-student')
        # Bulk creation avoids unrelated platform account-provisioning signals.
        get_user_model().objects.bulk_create([self.user])
        self.user = get_user_model().objects.get(username=self.user.username)
        self.subsection = UsageKey.from_string('ccx-block-v1:ORG+EXAM+run+ccx@1+type@sequential+block@exam')
        self.usage = self.subsection.course_key.make_usage_key('openassessment', 'response')
        self.exam = ProctoredExam.objects.create(
            course_id=str(self.usage.course_key), content_id=str(self.subsection), exam_name='Final',
            time_limit_mins=30, is_active=True,
        )
        self.structure = Mock()
        self.structure.__contains__ = Mock(return_value=True)
        self.structure.get_transformer_block_field.side_effect = (
            lambda _location, _transformer, field, *args: {self.subsection} if field == 'subsections' else None
        )
        fields = {'has_score': True, 'graded': True}
        self.structure.get_xblock_field.side_effect = lambda _key, field, *_args: fields.get(field)
        self.structure.post_order_traversal.return_value = [self.usage]
        # Only course publication/visibility and unrelated course grade recomputation are stubbed.
        course = self.enterContext(patch('lms.djangoapps.grades.exam_attempt_grades.CourseData'))
        course.return_value.structure = self.structure
        self.relay = self.enterContext(
            patch('lms.djangoapps.grades.signals.handlers.PROBLEM_WEIGHTED_SCORE_CHANGED.send')
        )
        self.enterContext(self.settings(FEATURES={'ENABLE_SPECIAL_EXAMS': True}))
        self.tracker = self.enterContext(patch('lms.djangoapps.grades.exam_attempt_grades.tracker'))

    def start_sitting(self):
        return ProctoredExamStudentAttempt.objects.create(
            user=self.user, proctored_exam=self.exam, started_at=now(), status='started',
        )

    def finish(self, attempt):
        with self.captureOnCommitCallbacks(execute=True):
            attempt.status, attempt.completed_at = 'submitted', now()
            attempt.save()
            self.submit_transition(attempt)

    def submit_transition(self, attempt):
        exam_attempt_status_signal.send(sender='edx_proctoring', attempt_id=attempt.pk, user_id=self.user.pk,
                                        status='submitted', is_practice_exam=False, full_name=None, profile_name=None,
                                        is_proctored=False, backend_supports_onboarding=False)

    def submit(self, **source_fields):
        student_item = dict(
            student_id=anonymous_id_for_user(self.user, self.usage.course_key),
            item_id=str(self.usage), course_id=str(self.usage.course_key), item_type='openassessment',
        )
        student_item.update(source_fields)
        submitted = api.create_submission(student_item, {'text': 'exam response'})
        # The ORA XBlock writes submission_uuid into its user-scoped StudentModule on success.
        state = json.dumps({'submission_uuid': submitted['uuid']})
        modules = StudentModule.objects.filter(student=self.user, course_id=self.usage.course_key,
                                               module_state_key=self.usage)
        if not modules.update(state=state):
            StudentModule.objects.bulk_create([StudentModule(
                student=self.user, course_id=self.usage.course_key, module_state_key=self.usage,
                module_type='openassessment', state=state,
            )])
        return submitted['uuid']

    def grade(self, uuid, earned, possible=100):
        with self.captureOnCommitCallbacks(execute=True):
            api.set_score(uuid, earned, possible)

    def test_first_grade_arriving_after_second_stays_with_its_sitting(self):
        first = self.start_sitting()
        original = self.submit()
        self.finish(first)
        second = self.start_sitting()
        retake = self.submit()
        self.finish(second)
        self.grade(retake, 80)
        self.grade(original, 60)
        source = Score.objects.get(submission__uuid=original)
        with self.captureOnCommitCallbacks(execute=True):
            record_submission_score(Score, source, created=True, raw=False, using='default')
        self.grade(original, 65)
        events = [call.args[1] for call in self.tracker.emit.call_args_list]
        self.assertEqual([(event['attempt_id'], event['earned']) for event in events],
                         [(second.pk, 80), (first.pk, 60), (first.pk, 60), (first.pk, 65)])
        self.assertEqual(events[1], events[2])
        self.assertEqual(events[1]['revision'], source.pk)
        self.assertGreater(events[3]['revision'], source.pk)
        self.assertEqual(events[1]['block_id'], str(self.subsection))
        self.assertEqual(events[1]['user_id'], self.user.pk)
        self.assertEqual(events[1]['graded_at'], source.created_at.isoformat())
        self.assertEqual(events[1]['possible'], 100)
        self.assertEqual(events[1]['course_id'], str(self.usage.course_key))

    def test_native_ora_master_course_field_preserves_ccx_actor_and_component(self):
        sitting = self.start_sitting()
        uuid = self.submit(course_id=str(self.usage.course_key.to_course_locator()))
        self.finish(sitting)
        self.grade(uuid, 80)
        event = self.tracker.emit.call_args.args[1]
        self.assertEqual((event['course_id'], event['user_id'], event['attempt_id'], event['earned']),
                         (str(self.usage.course_key), self.user.pk, sitting.pk, 80))

    def test_wrong_ora_course_component_or_actor_is_excluded(self):
        ccx = self.usage.course_key
        master = str(ccx.to_course_locator())
        cases = [
            {'course_id': str(ccx.replace(ccx='2'))},
            {'course_id': str(ccx.to_course_locator().replace(course='other'))},
            {'course_id': master, 'item_id': str(ccx.replace(ccx='2').make_usage_key('openassessment', 'response'))},
            {'course_id': master, 'item_id': str(self.usage.to_block_locator())},
            {'course_id': master, 'student_id': anonymous_id_for_user(self.user, ccx.to_course_locator())},
        ]
        for source_fields in cases:
            with self.subTest(source_fields=source_fields):
                sitting = self.start_sitting()
                uuid = self.submit(**source_fields)
                self.finish(sitting)
                self.grade(uuid, 80)
                self.assertIsNone(ExamAttemptSubmission.objects.get(pk=sitting.pk).submission_id)
        self.tracker.emit.assert_not_called()

    def test_native_ccx_grade_updates_use_both_ora_storage_keys_and_respect_resets(self):
        course = self.usage.course_key
        master = str(course.to_course_locator())
        student_id = anonymous_id_for_user(self.user, course)

        def course_scores():
            data = SimpleNamespace(course_key=course, structure=[self.usage])
            return SubsectionGradeFactory(self.user, course_data=data)._submissions_scores

        parent_row = self.submit(course_id=master)
        self.grade(parent_row, 60)
        self.assertEqual(self.relay.call_args.kwargs['course_id'], str(course))
        self.assertEqual(self.relay.call_args.kwargs['usage_id'], str(self.usage))
        self.assertEqual(course_scores()[str(self.usage)]['points_earned'], 60)
        self.assertTrue(_has_db_updated_with_new_score(
            None, self.usage, score_db_table='submissions', anonymous_user_id=student_id,
            expected_modified_time=to_timestamp(Score.objects.latest('pk').created_at), score_deleted=False,
        ))
        self.grade(self.submit(), 80)
        self.assertEqual(course_scores()[str(self.usage)]['points_earned'], 80)
        self.grade(parent_row, 65)
        self.assertEqual(course_scores()[str(self.usage)]['points_earned'], 65)
        api.reset_score(student_id, master, str(self.usage))
        self.assertEqual(self.relay.call_args.kwargs['course_id'], str(course))
        self.assertTrue(self.relay.call_args.kwargs['score_deleted'])
        self.assertNotIn(str(self.usage), course_scores())

    def test_ordinary_course_signal_keeps_its_course_and_block(self):
        block = self.usage.to_block_locator()
        source_course = str(block.course_key)
        uuid = self.submit(item_id=str(block), course_id=source_course,
                           student_id=anonymous_id_for_user(self.user, block.course_key))
        self.grade(uuid, 60)
        self.assertEqual(self.relay.call_args.kwargs['course_id'], source_course)
        self.assertEqual(self.relay.call_args.kwargs['usage_id'], str(block))

    def test_multiple_scorable_components_do_not_emit_a_partial_grade(self):
        sitting = self.start_sitting()
        self.structure.post_order_traversal.return_value = [self.usage, self.usage.replace(block_id='second')]
        self.grade(self.submit(), 100)
        self.finish(sitting)
        self.assertFalse(ExamAttemptSubmission.objects.exists())
        self.tracker.emit.assert_not_called()

    def test_no_response_at_close_remains_empty_when_transition_is_replayed(self):
        first = self.start_sitting()
        self.finish(first)
        self.start_sitting()
        self.grade(self.submit(), 100)
        self.submit_transition(first)
        self.assertIsNone(ExamAttemptSubmission.objects.get().submission_id)
        self.tracker.emit.assert_not_called()

    def test_hard_deletion_keeps_the_sitting_sealed(self):
        old = self.start_sitting()
        uuid = self.submit()
        self.finish(old)
        Submission.objects.get(uuid=uuid).delete()
        self.start_sitting()
        self.grade(self.submit(), 80)
        self.submit_transition(old)
        self.assertIsNone(ExamAttemptSubmission.objects.get(pk=old.pk).submission_id)
        self.tracker.emit.assert_not_called()

    def test_overlapping_sittings_do_not_claim_one_response(self):
        first = self.start_sitting()
        self.start_sitting()
        self.grade(self.submit(), 100)
        self.finish(first)
        self.assertIsNone(ExamAttemptSubmission.objects.get().submission_id)
        self.tracker.emit.assert_not_called()

    def test_unchanged_response_from_before_sitting_is_not_an_exam_grade(self):
        uuid = self.submit()
        sitting = self.start_sitting()
        self.grade(uuid, 100)
        self.finish(sitting)
        self.assertIsNone(ExamAttemptSubmission.objects.get().submission_id)
        self.tracker.emit.assert_not_called()

    def test_hand_in_during_new_ora_workflow_does_not_freeze_a_stale_response(self):
        sitting = self.start_sitting()
        original = self.submit()
        self.grade(original, 50)
        # ORA has inserted a new source response but has not saved its UUID to StudentModule yet.
        item = dict(student_id=anonymous_id_for_user(self.user, self.usage.course_key),
                    item_id=str(self.usage), course_id=str(self.usage.course_key), item_type='openassessment')
        replacement = api.create_submission(item, {'text': 'new response'})['uuid']
        self.finish(sitting)
        self.grade(replacement, 80)
        self.assertIsNone(ExamAttemptSubmission.objects.get(pk=sitting.pk).submission_id)
        self.tracker.emit.assert_not_called()

    def test_new_response_in_same_sitting_supersedes_previous_response(self):
        sitting = self.start_sitting()
        original = self.submit()
        self.grade(original, 50)
        replacement = self.submit()
        self.finish(sitting)
        self.tracker.emit.assert_not_called()
        self.grade(replacement, 80)
        self.grade(original, 20)
        self.grade(replacement, 0, 0)
        self.assertEqual([(call.args[1]['earned'], call.args[1]['possible'])
                          for call in self.tracker.emit.call_args_list], [(80, 100), (0, 0)])

    def test_grade_delivered_after_retired_submission_preserves_original_id(self):
        first = self.start_sitting()
        original = self.submit()
        self.finish(first)
        self.grade(original, 60)
        source = Score.objects.get(submission__uuid=original)
        # Instructor reset calls ORA.clear_student_state, which uses this destructive source reset.
        api.reset_score(anonymous_id_for_user(self.user, self.usage.course_key), str(self.usage.course_key),
                        str(self.usage), clear_state=True, emit_signal=False)
        second = self.start_sitting()
        self.grade(self.submit(), 80)
        self.finish(second)
        with self.assertRaises(SubmissionNotFoundError):
            self.grade(original, 30)
        with self.captureOnCommitCallbacks(execute=True):
            record_submission_score(Score, source, created=True, raw=False, using='default')
        rows = [call.args[1] for call in self.tracker.emit.call_args_list]
        self.assertEqual([(r['attempt_id'], r['earned']) for r in rows],
                         [(first.pk, 60), (second.pk, 80), (first.pk, 60)])
        self.assertEqual(rows[0]['revision'], rows[2]['revision'])
