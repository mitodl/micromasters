"""
Final grades of edX.org course runs, which can only come from the grades MicroMasters stored
"""
from datetime import timedelta

import pytest
from django.db import OperationalError
from django.urls import reverse
from django_redis import get_redis_connection

from backends.constants import BACKEND_EDX_ORG, BACKEND_MITX_ONLINE
from courses.factories import CourseRunFactory, ProgramFactory
from dashboard.factories import (CachedCertificateFactory,
                                 CachedCurrentGradeFactory,
                                 CachedEnrollmentFactory)
from dashboard.models import (CachedCurrentGrade, CachedEnrollment,
                              ProgramEnrollment, UserCacheRefreshTime)
from exams.factories import ExamRunFactory
from grades.api import (CACHE_KEY_FAILED_USERS_BASE_STR,
                        is_stored_grade_final)
from grades.models import CourseRunGradingStatus, FinalGrade
from grades.tasks import freeze_course_run_final_grades
from micromasters.utils import now_in_utc
from profiles.factories import SocialProfileFactory

pytestmark = [
    pytest.mark.usefixtures('mocked_opensearch'),
    pytest.mark.django_db,
]


@pytest.fixture(name='learner')
def learner_fixture():
    """A learner with only an edX.org social auth"""
    return SocialProfileFactory.create(user__social_auth__provider=BACKEND_EDX_ORG).user


@pytest.fixture(name='run')
def run_fixture(learner):
    """A past edX.org run the learner is verified in, with a stored grade of 35%"""
    now = now_in_utc()
    run = CourseRunFactory.create(
        course__program=ProgramFactory.create(live=True),
        courseware_backend=BACKEND_EDX_ORG,
        start_date=now - timedelta(days=120),
        end_date=now - timedelta(days=30),
        enrollment_start=now - timedelta(days=150),
        enrollment_end=now - timedelta(days=100),
        upgrade_deadline=None,
        freeze_grade_date=now - timedelta(days=20),
    )
    ProgramEnrollment.objects.create(user=learner, program=run.course.program)
    CachedEnrollmentFactory.create(user=learner, course_run=run)
    CachedCurrentGradeFactory.create(user=learner, course_run=run, data={
        'passed': False,
        'percent': 0.35,
        'course_id': run.edx_course_key,
        'username': learner.username,
    })
    yield run
    get_redis_connection('redis').delete(CACHE_KEY_FAILED_USERS_BASE_STR.format(run.edx_course_key))


def set_synced(user, synced_on, certificate=None):
    """Set when the learner's edX.org grades and certificates were last synced"""
    UserCacheRefreshTime.objects.update_or_create(user=user, defaults={
        'enrollment': synced_on,
        'current_grade': synced_on,
        'certificate': certificate or synced_on,
    })


def get_dashboard_runs(client, user):
    """Load the dashboard API and return the runs of the learner's only course"""
    client.force_login(user)
    resp = client.get(reverse('dashboard_api', args=[user.username]))
    assert resp.status_code == 200
    [program] = resp.data['programs']
    [course] = program['courses']
    return course['runs']


def get_dashboard_run(client, user):
    """Load the dashboard API and return the learner's only course run"""
    [run] = get_dashboard_runs(client, user)
    return run


@pytest.mark.parametrize('mode', ['verified', 'audit'])
@pytest.mark.parametrize('case', ['stale', 'stale certificates', 'never synced', 'no grade'])
def test_dashboard_grade_unavailable(client, learner, run, case, mode):
    """The dashboard loads, and a grade that may be out of date is neither shown nor made final"""
    CourseRunGradingStatus.objects.create(course_run=run, status='complete')
    enrollment = CachedEnrollment.objects.get(user=learner, course_run=run)
    enrollment.data['mode'] = mode
    enrollment.save()
    after_end = run.end_date + timedelta(days=1)
    before_end = run.end_date - timedelta(days=1)
    if case == 'stale':
        set_synced(learner, before_end)
    elif case == 'stale certificates':
        set_synced(learner, after_end, certificate=before_end)
    elif case == 'no grade':
        set_synced(learner, after_end)
        CachedCurrentGrade.objects.filter(user=learner).delete()

    dashboard_run = get_dashboard_run(client, learner)
    assert dashboard_run['status'] == 'grade-unavailable'
    assert 'final_grade' not in dashboard_run
    assert 'current_grade' not in dashboard_run
    assert not FinalGrade.objects.filter(user=learner).exists()


def test_dashboard_freezes_grade_synced_after_end(client, learner, run):
    """A grade synced after the run ended is made final"""
    CourseRunGradingStatus.objects.create(course_run=run, status='complete')
    set_synced(learner, run.end_date + timedelta(days=1))
    get_dashboard_run(client, learner)
    final_grade = FinalGrade.objects.get(user=learner, course_run=run)
    assert final_grade.grade == 0.35
    assert final_grade.passed is False


def test_dashboard_freezes_stale_pass(client, learner, run):
    """A stored pass is made final even if it was last synced before the run ended"""
    CourseRunGradingStatus.objects.create(course_run=run, status='complete')
    CachedCertificateFactory.create(user=learner, course_run=run)
    set_synced(learner, run.end_date - timedelta(days=1))
    get_dashboard_run(client, learner)
    assert FinalGrade.objects.get(user=learner, course_run=run).passed is True


def test_exam_course_ignores_certificate_sync(learner, run):
    """In a course with an exam the grade decides, so only the grade has to be synced after the run ended"""
    set_synced(learner, run.end_date + timedelta(days=1), certificate=run.end_date - timedelta(days=1))
    assert is_stored_grade_final(learner, run) is False
    ExamRunFactory.create(course=run.course)
    assert is_stored_grade_final(learner, run) is True
    set_synced(learner, run.end_date - timedelta(days=1), certificate=run.end_date + timedelta(days=1))
    assert is_stored_grade_final(learner, run) is False


def test_invalid_stored_data_is_not_final(learner, run):
    """Stored data that no grade can be computed from is skipped instead of raising"""
    set_synced(learner, run.end_date + timedelta(days=1))
    CachedEnrollment.objects.filter(user=learner).delete()
    assert is_stored_grade_final(learner, run) is False


@pytest.mark.parametrize('status, expected', [('generating', False), ('regenerating', False), ('notpassing', True)])
def test_pending_certificate_is_not_final(learner, run, status, expected):
    """A certificate edX.org was still creating isn't a fail, unless the course has an exam (the grade decides)"""
    set_synced(learner, run.end_date + timedelta(days=1))
    certificate = CachedCertificateFactory.create(user=learner, course_run=run)
    certificate.data['status'] = status
    certificate.save()
    assert is_stored_grade_final(learner, run) is expected
    ExamRunFactory.create(course=run.course)
    assert is_stored_grade_final(learner, run) is True


@pytest.mark.parametrize('mode, expected', [('verified', False), ('honor', False), ('audit', True)])
def test_passing_grade_without_certificate_is_not_final(learner, run, mode, expected):
    """A paid learner with a passing grade may have got the certificate after the last sync"""
    set_synced(learner, run.end_date + timedelta(days=1))
    enrollment = CachedEnrollment.objects.get(user=learner, course_run=run)
    enrollment.data['mode'] = mode
    enrollment.save()
    grade = CachedCurrentGrade.objects.get(user=learner, course_run=run)
    grade.data.update(passed=True, percent=0.85)
    grade.save()
    assert is_stored_grade_final(learner, run) is expected
    ExamRunFactory.create(course=run.course)
    assert is_stored_grade_final(learner, run) is True


def test_dashboard_passing_grade_without_certificate(client, learner, run):
    """A passing grade without a certificate is shown as unavailable, not saved as a fail"""
    CourseRunGradingStatus.objects.create(course_run=run, status='complete')
    set_synced(learner, run.end_date + timedelta(days=1))
    grade = CachedCurrentGrade.objects.get(user=learner, course_run=run)
    grade.data.update(passed=True, percent=0.85)
    grade.save()
    assert get_dashboard_run(client, learner)['status'] == 'grade-unavailable'
    assert not FinalGrade.objects.filter(user=learner).exists()


def test_temporary_error_is_not_hidden(mocker, learner, run):
    """An error that isn't about the stored data is raised, so the grade isn't reported as unavailable"""
    set_synced(learner, run.end_date + timedelta(days=1))
    mocker.patch('grades.api.get_final_grade', side_effect=OperationalError)
    with pytest.raises(OperationalError):
        is_stored_grade_final(learner, run)



def test_only_mitxonline_runs_are_offered(client, learner, run):
    """The next run offered is one the learner can enroll in, even if an edX.org run comes first"""
    CourseRunGradingStatus.objects.create(course_run=run, status='complete')
    now = now_in_utc()
    dates = {
        'course': run.course,
        'start_date': now + timedelta(days=10),
        'end_date': now + timedelta(days=90),
        'enrollment_start': now - timedelta(days=1),
        'enrollment_end': now + timedelta(days=20),
    }
    CourseRunFactory.create(courseware_backend=BACKEND_EDX_ORG, **dates)
    assert [item['status'] for item in get_dashboard_runs(client, learner)] == ['grade-unavailable']

    offered = CourseRunFactory.create(courseware_backend=BACKEND_MITX_ONLINE, **dates)
    assert [(item['course_id'], item['status']) for item in get_dashboard_runs(client, learner)] == [
        (run.edx_course_key, 'grade-unavailable'),
        (offered.edx_course_key, 'offered'),
    ]


@pytest.mark.parametrize('days, expected', [(1, True), (-1, False)])
def test_no_end_date_uses_freeze_date(learner, run, days, expected):
    """Without an end date, the last sync is compared with the freeze date"""
    run.end_date = None
    set_synced(learner, run.freeze_grade_date + timedelta(days=days))
    assert is_stored_grade_final(learner, run) is expected


def test_freeze_task_completes_without_stale_grades(mocker, learner, run):
    """The freeze task skips a stale grade, then completes the run"""
    # celery doesn't store group results when it runs tasks eagerly
    mocker.patch('celery.result.GroupResult.restore')
    set_synced(learner, run.end_date - timedelta(days=1))
    freeze_course_run_final_grades(run.id)
    assert CourseRunGradingStatus.is_pending(run)
    freeze_course_run_final_grades(run.id)
    assert CourseRunGradingStatus.is_complete(run)
    assert not FinalGrade.objects.filter(course_run=run).exists()
