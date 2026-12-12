"""Publish a native grade only when the scored response identifies a single exam sitting."""

import json
import logging
from contextlib import nullcontext
from dataclasses import asdict, dataclass

from ccx_keys.locator import CCXBlockUsageLocator, CCXLocator
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_save
from django.dispatch import receiver
from edx_proctoring.models import ProctoredExamStudentAttempt
from edx_proctoring.signals import exam_attempt_status_signal
from edx_proctoring.statuses import ProctoredExamStudentAttemptStatus
from eventtracking import tracker
from opaque_keys.edx.keys import CourseKey, UsageKey
from submissions.models import Score, Submission

from common.djangoapps.student.models import anonymous_id_for_user
from lms.djangoapps.courseware.masquerade import is_masquerading
from lms.djangoapps.courseware.models import StudentModule
from lms.djangoapps.grades.course_data import CourseData
from lms.djangoapps.grades.models import ExamAttemptSubmission
from lms.djangoapps.grades.transformer import GradesTransformer

log = logging.getLogger(__name__)
GRADE_EVENT = 'edx.grades.exam_attempt.grade_calculated'
IN_PROGRESS = (ProctoredExamStudentAttemptStatus.started, ProctoredExamStudentAttemptStatus.ready_to_submit)


@dataclass(frozen=True)
class ExamAttemptScope:
    """Immutable identifiers captured before the student submits an answer."""

    course_id: str
    block_id: str
    user_id: int
    attempt_id: int


def get_exam_attempt_scope(user, usage_key):
    """Find the learner's running sitting if the component provides its entire graded score."""
    if not isinstance(usage_key, CCXBlockUsageLocator) or not user.is_authenticated:
        return None
    if not settings.FEATURES.get('ENABLE_SPECIAL_EXAMS') or is_masquerading(user, usage_key.course_key):
        return None

    attempts = list(ProctoredExamStudentAttempt.objects.filter(
        user_id=user.pk, proctored_exam__course_id=str(usage_key.course_key),
        proctored_exam__is_active=True, proctored_exam__is_practice_exam=False, is_sample_attempt=False,
        started_at__isnull=False, completed_at__isnull=True,
        status__in=IN_PROGRESS,
    ).values_list('pk', 'proctored_exam__content_id'))
    if not attempts:
        return None

    structure = CourseData(user, course_key=usage_key.course_key).structure
    if usage_key not in structure:
        return None
    subsections = structure.get_transformer_block_field(usage_key, GradesTransformer, 'subsections', set())
    if len(subsections) != 1:
        return None
    subsection = next(iter(subsections))
    matches = [pk for pk, content_id in attempts if content_id in (str(subsection), str(subsection.to_block_locator()))]
    if len(matches) == 1 and _graded_component(structure, subsection) == usage_key:
        return ExamAttemptScope(str(usage_key.course_key), str(subsection), user.pk, matches[0])
    return None


def _graded_component(structure, subsection):
    """Use the grades transformer's learner-visible structure; a component grade must cover the whole subsection."""
    if subsection not in structure or not structure.get_xblock_field(subsection, 'graded', False):
        return None
    scorable = [
        key for key in structure.post_order_traversal(start_node=subsection)
        if structure.get_xblock_field(key, 'has_score', False)
    ]
    if len(scorable) != 1:
        return None
    component = scorable[0]
    explicitly_graded = structure.get_transformer_block_field(
        component, GradesTransformer, GradesTransformer.EXPLICIT_GRADED_FIELD_NAME,
    )
    weight = structure.get_xblock_field(component, 'weight')
    if explicitly_graded is False or (weight is not None and weight <= 0):
        return None
    return component


def emit_exam_attempt_grade(scope, earned, possible, graded_at, revision):
    """Emit the source score revision without copying learner responses or mutable grade summaries."""
    data = dict(asdict(scope), earned=earned, possible=possible, graded_at=graded_at.isoformat(), revision=revision)
    context = {'event_source': 'server', 'user_id': scope.user_id, 'course_id': scope.course_id}
    with tracker.get_tracker().context(GRADE_EVENT, context):
        tracker.emit(GRADE_EVENT, data)


def capture_exam_submission(user, block, handler, suffix):
    """Capture a synchronous CAPA check at acceptance. Other handlers take the normal path."""
    if getattr(block, 'category', None) == 'problem' and (handler, suffix) == ('xmodule_handler', 'problem_check'):
        try:
            scope = get_exam_attempt_scope(user, block.location)
            if scope:
                from .capa_exam_grade import capture_capa_result
                return capture_capa_result(scope, block)
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception("Unable to capture an active exam sitting")
    return nullcontext()


def _emit_submission_score(score, using='default'):
    """Look up only the exact submission graded; the learner may now be in another sitting."""
    if score.reset or score.submission_id is None:
        return
    binding = ExamAttemptSubmission.objects.using(using).filter(submission_id=score.submission_id).first()
    if binding:
        scope = ExamAttemptScope(str(binding.subsection.course_key), str(binding.subsection),
                                 binding.user_id, binding.attempt_id)
        # A submissions grade of 0/0 explicitly withholds this response's earlier grade.
        emit_exam_attempt_grade(scope, score.points_earned, score.points_possible, score.created_at, score.pk)


@receiver(exam_attempt_status_signal, dispatch_uid='grades.exam_attempt.freeze_submission')
def finalize_exam_submission(sender, attempt_id, user_id, status, is_practice_exam, **kwargs):
    """Freeze ORA's accepted response UUID during the native submitted transition, before state can be reset."""
    if sender != 'edx_proctoring' or status != ProctoredExamStudentAttemptStatus.submitted or is_practice_exam:
        return
    if not settings.FEATURES.get('ENABLE_SPECIAL_EXAMS'):
        return
    try:
        # Instructor reset deletes the native attempt before clearing the learner's XBlock state.
        with transaction.atomic():
            attempt = ProctoredExamStudentAttempt.objects.select_for_update().select_related('proctored_exam').filter(
                pk=attempt_id, user_id=user_id, status=status, started_at__isnull=False, completed_at__isnull=False,
                is_sample_attempt=False, proctored_exam__course_id__startswith='ccx-v1:',
            ).first()
            if attempt is None:
                return
            course = CourseKey.from_string(attempt.proctored_exam.course_id)
            subsection = UsageKey.from_string(attempt.proctored_exam.content_id)
            if not isinstance(course, CCXLocator) or subsection.course_key not in (course, course.to_course_locator()):
                return
            if subsection.block_type != 'sequential':
                return
            subsection = course.make_usage_key('sequential', subsection.block_id)
            component = _graded_component(CourseData(attempt.user, course_key=course).structure, subsection)
            if component is None or component.block_type != 'openassessment':
                return
            if ExamAttemptSubmission.objects.filter(pk=attempt_id).exists():
                return
            # This is the UUID ORA writes on accepting a response. An unchanged response from before the
            # sitting, or one written after the exam closed, cannot provide this exam's grade.
            state = StudentModule.objects.select_for_update().filter(
                student_id=user_id, course_id=course, module_state_key=component,
            ).values_list('state', flat=True).first()
            accepted_uuid = json.loads(state or '{}').get('submission_uuid')
            submission = None
            if accepted_uuid:
                # ORA can store the master course on StudentItem while the LMS runtime gives it
                # the CCX's exact component key and course-specific anonymous learner ID.
                responses = Submission.objects.filter(
                    team_submission_id__isnull=True, student_item__item_type='openassessment',
                    student_item__course_id__in=(str(course), str(course.to_course_locator())),
                    student_item__item_id=str(component),
                    student_item__student_id=anonymous_id_for_user(attempt.user, course),
                    created_at__gte=attempt.started_at, created_at__lte=attempt.completed_at,
                )
                latest = responses.order_by('-pk').first()
                # ORA creates the response before updating StudentModule. Hand-in can fall
                # between those writes; never freeze an older UUID in that case.
                if latest and str(latest.uuid) == accepted_uuid:
                    submission = latest
                if submission and ProctoredExamStudentAttempt.objects.filter(
                    Q(completed_at__isnull=True) | Q(completed_at__gte=submission.created_at),
                    proctored_exam_id=attempt.proctored_exam_id, user_id=user_id, started_at__lte=submission.created_at,
                ).exclude(pk=attempt_id).exists():
                    submission = None
            # An empty selection prevents a replay from picking up another sitting's response.
            ExamAttemptSubmission.objects.create(
                attempt_id=attempt_id, user_id=user_id, subsection=subsection, submission=submission,
            )
            if submission:
                def after_commit():
                    latest = Score.objects.filter(submission_id=submission.pk).order_by('-pk').first()
                    if latest:
                        _emit_submission_score(latest)
                transaction.on_commit(after_commit, robust=True)
    except Exception:  # pylint: disable=broad-exception-caught
        log.exception("Unable to capture Open Assessment for submitted exam sitting %s", attempt_id)


@receiver(post_save, sender=Score, dispatch_uid='grades.exam_attempt.record_submission_score')
def record_submission_score(sender, instance, created, raw, using, **kwargs):
    """Deliver committed immutable submissions scores, including original-sitting late grades."""
    if not settings.FEATURES.get('ENABLE_SPECIAL_EXAMS'):
        return
    if created and not raw and instance.submission_id and not instance.reset:
        def after_commit():
            _emit_submission_score(instance, using=using)
        transaction.on_commit(after_commit, using=using, robust=True)
