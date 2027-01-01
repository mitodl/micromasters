"""
edX.org-era records keep working from the data MicroMasters stores, without any call to edX.org.

edX.org revoked the MicroMasters OAuth client, so every page and job a learner with edX.org
course runs can reach must work from stored enrollments, certificates and grades.
"""
# pylint: disable=redefined-outer-name
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from django.urls import reverse
from edx_api.client import EdxApi
from requests.adapters import HTTPAdapter
from rest_framework import status

from backends.constants import (BACKEND_EDX_ORG, BACKEND_MITX_ONLINE,
                                COURSEWARE_BACKEND_URL)
from cms.factories import (ImageFactory, ProgramCertificateSignatoriesFactory,
                           ProgramLetterSignatoryFactory, ProgramPageFactory)
from courses.factories import CourseRunFactory, ProgramFactory
from dashboard.factories import (CachedCertificateFactory,
                                 CachedCurrentGradeFactory,
                                 CachedEnrollmentFactory,
                                 UserCacheRefreshTimeFactory)
from dashboard.models import ProgramEnrollment
from grades.api import freeze_user_final_grade
from grades.factories import (MicromastersProgramCertificateFactory,
                              MicromastersProgramCommendationFactory)
from grades.models import FinalGrade
from micromasters.utils import now_in_utc
from profiles.factories import SocialProfileFactory
from search.indexing_api import serialize_program_enrolled_user

pytestmark = [
    pytest.mark.usefixtures('mocked_opensearch'),
    pytest.mark.django_db,
]


def is_edxorg_url(url):
    """True if the URL is on an edX.org host or the configured edX.org backend host"""
    host = urlparse(url or '').hostname or ''
    configured_host = urlparse(COURSEWARE_BACKEND_URL[BACKEND_EDX_ORG]).hostname
    return host == 'edx.org' or host.endswith('.edx.org') or host == configured_host


@pytest.fixture(autouse=True)
def no_edxorg_calls(mocker):
    """
    Fail the test if it built an edX API client for edX.org or sent a request to an edX.org host.

    The dashboard catches and logs errors while refreshing caches, so the attempts are recorded
    and checked at teardown instead of raised where they happen.
    """
    attempts = []
    edx_api_init = EdxApi.__init__
    send = HTTPAdapter.send

    def guarded_init(client, credentials, base_url, *args, **kwargs):
        if is_edxorg_url(base_url):
            attempts.append(f'EdxApi client for {base_url}')
        edx_api_init(client, credentials, base_url, *args, **kwargs)

    def guarded_send(adapter, request, *args, **kwargs):
        if is_edxorg_url(request.url):
            attempts.append(f'HTTP call to {request.url}')
            raise AssertionError(f'HTTP call to edX.org: {request.url}')
        return send(adapter, request, *args, **kwargs)

    mocker.patch.object(EdxApi, '__init__', guarded_init)
    mocker.patch.object(HTTPAdapter, 'send', guarded_send)
    yield
    assert not attempts, attempts


@pytest.fixture
def edxorg_learner():
    """
    A learner who passed an edX.org course run: only an edX.org social auth, the stored
    enrollment, certificate and grade, old edX.org refresh timestamps, a program certificate
    and a Program Letter
    """
    now = now_in_utc()
    user = SocialProfileFactory.create(user__social_auth__provider=BACKEND_EDX_ORG).user
    program = ProgramFactory.create(live=True)
    run = CourseRunFactory.create(
        course__program=program,
        courseware_backend=BACKEND_EDX_ORG,
        start_date=now - timedelta(days=120),
        end_date=now - timedelta(days=30),
        enrollment_start=now - timedelta(days=150),
        enrollment_end=now - timedelta(days=100),
        upgrade_deadline=now - timedelta(days=60),
        freeze_grade_date=now - timedelta(days=20),
    )
    enrollment = ProgramEnrollment.objects.create(user=user, program=program)
    CachedEnrollmentFactory.create(user=user, course_run=run)
    CachedCertificateFactory.create(user=user, course_run=run)
    CachedCurrentGradeFactory.create(user=user, course_run=run, data={
        "passed": True,
        "percent": 0.9,
        "course_id": run.edx_course_key,
        "username": user.username,
    })
    # last synced before the run ended: the stored pass still counts
    old = now - timedelta(days=40)
    UserCacheRefreshTimeFactory.create(user=user, enrollment=old, certificate=old, current_grade=old)

    program_certificate = MicromastersProgramCertificateFactory.create(user=user, program=program)
    program_page = ProgramPageFactory.create(program=program)
    ProgramCertificateSignatoriesFactory.create(program_page=program_page)
    letter = MicromastersProgramCommendationFactory.create(user=user, program=program)
    ProgramLetterSignatoryFactory.create(program_page=program_page)
    program_page.program_letter_logo = ImageFactory()
    program_page.program_letter_text = "<p>Congratulations</p>"
    program_page.save()

    return SimpleNamespace(
        user=user,
        program=program,
        run=run,
        enrollment=enrollment,
        program_certificate=program_certificate,
        letter=letter,
    )


def test_grade_freeze_uses_stored_grades(edxorg_learner):
    """An edX.org course run's final grade is frozen from the stored grade and certificate"""
    final_grade = freeze_user_final_grade(edxorg_learner.user, edxorg_learner.run, raise_on_exception=True)
    assert final_grade.passed is True
    assert final_grade.grade == 0.9
    assert FinalGrade.objects.filter(user=edxorg_learner.user, course_run=edxorg_learner.run).exists()


def test_dashboard(client, edxorg_learner):
    """The dashboard API shows the passed edX.org course run, and the stored data counts as fresh"""
    freeze_user_final_grade(edxorg_learner.user, edxorg_learner.run, raise_on_exception=True)
    client.force_login(edxorg_learner.user)
    resp = client.get(reverse('dashboard_api', args=[edxorg_learner.user.username]))
    assert resp.status_code == status.HTTP_200_OK
    # edX.org is not a synced backend, so its old cache timestamps are not checked for freshness
    assert resp.data['is_edx_data_fresh'] is True
    assert resp.data['invalid_backend_credentials'] == []
    [program] = resp.data['programs']
    [course] = program['courses']
    [run] = course['runs']
    assert run['course_id'] == edxorg_learner.run.edx_course_key
    assert run['status'] == 'passed'
    assert run['final_grade'] == 90


def test_program_record(client, edxorg_learner):
    """The program record, and its shared version, list the edX.org course"""
    freeze_user_final_grade(edxorg_learner.user, edxorg_learner.run, raise_on_exception=True)
    client.force_login(edxorg_learner.user)
    resp = client.get(reverse('grade_records', kwargs={'enrollment_id': edxorg_learner.enrollment.id}))
    assert resp.status_code == status.HTTP_200_OK
    assert edxorg_learner.run.course.title in resp.content.decode('utf-8')

    edxorg_learner.enrollment.share_hash = 'share-hash'
    edxorg_learner.enrollment.save()
    client.logout()
    resp = client.get(reverse('shared_grade_records', kwargs={
        'enrollment_id': edxorg_learner.enrollment.id,
        'record_share_hash': 'share-hash',
    }))
    assert resp.status_code == status.HTTP_200_OK
    assert edxorg_learner.run.course.title in resp.content.decode('utf-8')


def test_program_certificate_and_letter(client, edxorg_learner):
    """The program certificate and the Program Letter pages render"""
    resp = client.get(reverse('program-certificate', args=[edxorg_learner.program_certificate.hash]))
    assert resp.status_code == status.HTTP_200_OK
    resp = client.get(reverse('program_letter', args=[edxorg_learner.letter.uuid]))
    assert resp.status_code == status.HTTP_200_OK


def test_profile(client, edxorg_learner):
    """The learner page and the profile API work"""
    client.force_login(edxorg_learner.user)
    username = edxorg_learner.user.username
    assert client.get(reverse('ui-users', args=[username])).status_code == status.HTTP_200_OK
    resp = client.get(reverse('profile-detail', args=[username]))
    assert resp.status_code == status.HTTP_200_OK
    assert resp.data['username'] == username


def test_learner_search_document(edxorg_learner):
    """The learner search document is built from the stored data"""
    freeze_user_final_grade(edxorg_learner.user, edxorg_learner.run, raise_on_exception=True)
    serialized = serialize_program_enrolled_user(edxorg_learner.enrollment)
    assert serialized['user_id'] == edxorg_learner.user.id
    [course] = serialized['program']['courses']
    assert course['final_grade'] == 90.0


def test_mitxonline_only_learner(client, mocker, edxorg_learner):
    """A learner with no edX.org username can use the dashboard and profile of a program with edX.org runs"""
    update_cache = mocker.patch('dashboard.api.update_cache_for_backend')
    user = SocialProfileFactory.create(user__social_auth__provider=BACKEND_MITX_ONLINE).user
    enrollment = ProgramEnrollment.objects.create(user=user, program=edxorg_learner.program)
    client.force_login(user)
    resp = client.get(reverse('dashboard_api', args=[user.username]))
    assert resp.status_code == status.HTTP_200_OK
    update_cache.assert_called_once_with(user, BACKEND_MITX_ONLINE)
    [course] = resp.data['programs'][0]['courses']
    assert course['title'] == edxorg_learner.run.course.title
    assert client.get(reverse('ui-users', args=[user.username])).status_code == status.HTTP_200_OK
    assert client.get(reverse('profile-detail', args=[user.username])).status_code == status.HTTP_200_OK
    assert serialize_program_enrolled_user(enrollment)['user_id'] == user.id
