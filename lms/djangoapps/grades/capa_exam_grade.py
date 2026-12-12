"""Export an accepted, synchronously scored CAPA response from its original managed sitting."""

import logging
from contextlib import contextmanager
from math import isfinite

from django.conf import settings
from django.db import transaction

from lms.djangoapps.courseware.models import StudentModule, StudentModuleHistory
from lms.djangoapps.grades.exam_attempt_grades import emit_exam_attempt_grade
from xmodule.capa_block import GRADING_METHOD

log = logging.getLogger(__name__)


@contextmanager
def capture_capa_result(scope, block):
    """Keep the request's sitting and score together, even if publishing happens after a retake."""
    previous_attempts = block.attempts
    yield
    try:
        if block.attempts != previous_attempts + 1 or block.grading_method != GRADING_METHOD.LAST_SCORE:
            return
        # A queued responder can publish a provisional score before its external grader finishes.
        if block.lcp.is_queued() or any(hasattr(r, 'update_score') for r in block.lcp.responders.values()):
            return
        history = StudentModuleHistory
        if settings.FEATURES.get('ENABLE_CSMH_EXTENDED'):
            from lms.djangoapps.coursewarehistoryextended.models import StudentModuleHistoryExtended

            history = StudentModuleHistoryExtended
        module_id = StudentModule.objects.filter(
            student_id=scope.user_id, course_id=scope.course_id, module_state_key=block.location,
        ).values_list('pk', flat=True).first()
        version = history.request_history_id(module_id)
        if version is None:
            return
        # Freeze the score CAPA just published. The request's history ID orders revisions
        # even if a problem reset restarts its response counter.
        earned, possible = block.score.raw_earned, block.score.raw_possible
        if not isfinite(possible) or possible <= 0 or not 0 <= earned <= possible:
            return
        graded_at = block.last_submission_time

        def publish_grade():
            emit_exam_attempt_grade(scope, earned, possible, graded_at, version)

        transaction.on_commit(publish_grade, robust=True)
    except Exception:  # pylint: disable=broad-exception-caught
        log.exception("Unable to publish the CAPA result for exam attempt %s", scope.attempt_id)
