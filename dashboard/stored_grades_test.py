"""
Final grades of edX.org course runs, which can only come from the grades MicroMasters stored
"""
from datetime import timedelta

import pytest
from django.urls import reverse
from django_redis import get_redis_connection

from backends.constants import BACKEND_EDX_ORG
from courses.factories import CourseRunFactory, ProgramFactory
from dashboard.factories import (CachedCertificateFactory,
                                 CachedCurrentGradeFactory,
                                 CachedEnrollmentFactory)
from dashboard.models import (CachedCurrentGrade, CachedEnrollment,
                              ProgramEnrollment, UserCacheRefreshTime)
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


def get_dashboard_run(client, user):
    """Load the dashboard API and return the learner's only course run"""
    client.force_login(user)
    resp = client.get(reverse('dashboard_api', args=[user.username]))
    assert resp.status_code == 200
    [program] = resp.data['programs']
    [course] = program['courses']
    [run] = course['runs']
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
