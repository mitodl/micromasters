"""
What happens when a learner who has only an edX.org login signs in with MITx Online.

These run the real login pipeline (SOCIAL_AUTH_PIPELINE) with only the MITx Online calls mocked.
"""
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.http import HttpResponseRedirect
from django.test import RequestFactory
from social_core.exceptions import AuthException
from social_django.utils import load_backend, load_strategy

from backends.constants import BACKEND_EDX_ORG, BACKEND_MITX_ONLINE
from dashboard.factories import ProgramEnrollmentFactory
from micromasters.factories import UserFactory, UserSocialAuthFactory

pytestmark = pytest.mark.django_db
User = get_user_model()

MITXONLINE_USERNAME = "learner-mitxonline"


@pytest.fixture(name="edxorg_learner")
def edxorg_learner_fixture():
    """An active learner with only an edX.org login and a program enrollment"""
    user = UserFactory.create(email="Learner@Example.com")
    UserSocialAuthFactory.create(user=user, provider=BACKEND_EDX_ORG, uid="learner-edxorg")
    enrollment = ProgramEnrollmentFactory.create(user=user)
    return user, enrollment


def mitxonline_login(email, *, mitxonline_active=True):
    """Run the login pipeline as if MITx Online returned a user with this email"""
    request = RequestFactory().get("/complete/mitxonline/")
    request.session = SessionStore()
    strategy = load_strategy(request)
    backend = load_backend(strategy, BACKEND_MITX_ONLINE, redirect_uri="/complete/mitxonline/")
    user_data = {"name": "Learner Example", "username": MITXONLINE_USERNAME, "email": email}
    account = {"is_active": mitxonline_active, "name": "Learner Example", "email": email}
    with patch.object(backend, "user_data", return_value=user_data), patch.object(
        backend, "get_json", return_value=account
    ), patch("backends.pipeline_api.get_redis_connection"):
        return backend.do_auth("access-token", response={"access_token": "access-token"})


@pytest.mark.parametrize("email", ["Learner@Example.com", "learner@example.com", "LEARNER@EXAMPLE.COM"])
def test_same_email_signs_in_to_existing_account(edxorg_learner, email):
    """The MITx Online login is added to the existing account, so the learner keeps their records"""
    user, enrollment = edxorg_learner
    users_before = User.objects.count()
    result = mitxonline_login(email)

    assert result == user
    assert set(user.social_auth.values_list("provider", flat=True)) == {BACKEND_EDX_ORG, BACKEND_MITX_ONLINE}
    assert user.social_auth.get(provider=BACKEND_MITX_ONLINE).uid == MITXONLINE_USERNAME
    assert list(user.programenrollment_set.all()) == [enrollment]
    assert User.objects.count() == users_before


def test_mitxonline_account_not_active(edxorg_learner):
    """An inactive MITx Online account is sent to verify its email, and nothing is linked"""
    user, _ = edxorg_learner
    result = mitxonline_login(user.email, mitxonline_active=False)

    assert isinstance(result, HttpResponseRedirect)
    assert not user.social_auth.filter(provider=BACKEND_MITX_ONLINE).exists()


def test_different_email_creates_new_account(edxorg_learner):
    """With a different email the learner gets a new, empty account (support has to merge them)"""
    user, _ = edxorg_learner
    result = mitxonline_login("someone.else@example.com")

    assert result != user
    assert not result.programenrollment_set.exists()
    assert not user.social_auth.filter(provider=BACKEND_MITX_ONLINE).exists()


def test_inactive_existing_account_creates_new_account(edxorg_learner):
    """An inactive MicroMasters account isn't matched, so a new account is created"""
    user, _ = edxorg_learner
    user.is_active = False
    user.save()
    result = mitxonline_login(user.email)

    assert result != user
    assert not user.social_auth.filter(provider=BACKEND_MITX_ONLINE).exists()


def test_two_accounts_with_the_same_email_fail(edxorg_learner):
    """If two active accounts share the email, the login fails and nothing is linked"""
    user, _ = edxorg_learner
    UserFactory.create(email="learner@example.com")

    with pytest.raises(AuthException):
        mitxonline_login(user.email)
    assert not user.social_auth.filter(provider=BACKEND_MITX_ONLINE).exists()


def test_inactive_duplicate_is_ignored(edxorg_learner):
    """
    With one active and one inactive account on the email, the learner signs in to the active one.
    Switching off empty duplicate accounts relies on this.
    """
    user, enrollment = edxorg_learner
    UserFactory.create(email="learner@example.com", is_active=False)
    users_before = User.objects.count()
    result = mitxonline_login(user.email)

    assert result == user
    assert user.social_auth.filter(provider=BACKEND_MITX_ONLINE).exists()
    assert list(user.programenrollment_set.all()) == [enrollment]
    assert User.objects.count() == users_before
