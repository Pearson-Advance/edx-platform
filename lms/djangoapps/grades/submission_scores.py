"""Resolve Open Assessment submissions for the learner and CCX that own the component."""

from ccx_keys.locator import CCXBlockUsageLocator
from opaque_keys import InvalidKeyError
from submissions.models import ScoreSummary
from submissions.serializers import UnannotatedScoreSerializer

from common.djangoapps.student.models import anonymous_id_for_user


def submission_grading_course(course_id, item_id, user, student_id):
    """ORA can persist its master course ID alongside a CCX component and course-specific learner ID."""
    if not item_id.startswith(f'{CCXBlockUsageLocator.CANONICAL_NAMESPACE}:'):
        return course_id
    try:
        component = CCXBlockUsageLocator.from_string(item_id)
    except InvalidKeyError:
        return None
    if component.block_type != 'openassessment' or course_id == str(component.course_key):
        return course_id
    course = component.course_key
    if course_id == str(course.to_course_locator()) and student_id == anonymous_id_for_user(user, course):
        return str(course)
    return None


def ccx_open_assessment_scores(course, student_id, components):
    """Read each exact component's native latest score across its two supported storage namespaces."""
    summaries = ScoreSummary.objects.filter(
        student_item__course_id__in=(str(course), str(course.to_course_locator())),
        student_item__student_id=student_id,
        student_item__item_type='openassessment',
        student_item__item_id__in=components,
    ).select_related('student_item', 'latest__submission').order_by('latest_id')
    scores = {}
    for summary in summaries:
        # Keep the newer source revision even when it hides the earlier score.
        scores[summary.student_item.item_id] = (
            None if summary.latest.is_hidden() else UnannotatedScoreSerializer(summary.latest).data
        )
    return scores
