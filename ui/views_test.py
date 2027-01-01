"""
Test end to end django views.
"""
import json
from unittest.mock import patch, Mock
from urllib.parse import parse_qs, urlparse

import ddt
from django.conf import settings
from django.db.models.signals import post_save
from django.test import RequestFactory, override_settings
from django.urls import reverse
from factory import Iterator
from factory.django import mute_signals
from factory.fuzzy import FuzzyText
from rest_framework import status
from rolepermissions.permissions import available_perm_status
from social_core.exceptions import AuthFailed
from social_django.middleware import SocialAuthExceptionMiddleware
from social_django.utils import load_strategy
from wagtail.images.models import Image
from wagtail.images.tests.utils import get_test_image_file

from backends.constants import BACKEND_EDX_ORG, BACKEND_MITX_ONLINE
from cms.factories import (FacultyFactory, InfoLinksFactory,
                           ProgramCourseFactory, SemesterDateFactory)
from cms.models import HomePage, ProgramPage
from cms.serializers import ProgramPageSerializer
from courses.factories import ProgramFactory, CourseFactory
from micromasters.serializers import serialize_maybe_user
from micromasters.factories import UserSocialAuthFactory
from profiles.factories import ProfileFactory, SocialProfileFactory
from roles.models import Role
from search.base import MockedESTestCase
from ui.url_utils import DASHBOARD_URL

# pylint: disable=too-many-lines


class ViewsTests(MockedESTestCase):
    """
    Test that the views work as expected.
    """
    def create_and_login_user(self):
        """
        Create and login a user
        """
        profile = SocialProfileFactory.create(
            agreed_to_terms_of_service=True,
            filled_out=True,
        )
        UserSocialAuthFactory.create(user=profile.user, provider='not_edx')
        self.client.force_login(profile.user)
        return profile


@ddt.ddt
class TestHomePage(ViewsTests):
    """
    Tests for home page
    """

    def test_program_liveness(self):
        """Verify only 'live' program visible on homepage"""
        program_live_true = ProgramFactory.create(live=True)
        program_live_false = ProgramFactory.create(live=False)
        response = self.client.get('/')
        self.assertContains(
            response,
            program_live_true.description,
            status_code=200
        )
        self.assertNotContains(
            response,
            program_live_false.description,
            status_code=200
        )

    def test_program_link(self):
        """Verify that program links are present in home page if ProgramPage is set"""
        program = ProgramFactory.create(live=True)
        program_page = ProgramPage(program=program, title="Test Program")
        homepage = HomePage.objects.first()
        homepage.add_child(instance=program_page)
        program_page.save_revision().publish()

        response = self.client.get('/')
        self.assertContains(
            response,
            program_page.url,
            status_code=200
        )

    def test_program_page(self):
        """Verify that ProgramPage is passed in the context if and only if it's available"""
        program_with_page = ProgramFactory.create(live=True)
        program_page = ProgramPage(program=program_with_page, title="Test Program")
        homepage = HomePage.objects.first()
        homepage.add_child(instance=program_page)
        program_page.save_revision().publish()

        program_without_page = ProgramFactory.create(live=True)
        response = self.client.get('/')
        assert response.context['programs'] == [
            (program_with_page, program_page),
            (program_without_page, None),
        ]

    def test_login_button(self):
        """Verify that we see a login button if not logged in"""
        response = self.client.get('/')
        self.assertContains(response, "Create Account")

    def test_sign_out_button(self):
        """Verify that we see a sign out button if logged in"""
        self.create_and_login_user()
        response = self.client.get('/')
        self.assertContains(response, 'Sign Out')

    def test_login_button_links_to_signin_page(self):
        """Verify that the login buttons link to the MicroMasters sign in page by default"""
        response = self.client.get('/')
        assert response.context["SIGN_IN_URL"] == reverse('signin')
        self.assertContains(response, f'class="mdl-button button-login" href="{reverse("signin")}"')

    def test_login_button_links_to_mitxonline_login(self):
        """Verify that the login buttons start the MITx Online login when the MITXONLINE_DIRECT_LOGIN flag is set"""
        with self.settings(FEATURES={"MITXONLINE_DIRECT_LOGIN": True}):
            response = self.client.get('/')
        mitxonline_login_url = reverse('social:begin', args=['mitxonline'])
        assert response.context["SIGN_IN_URL"] == mitxonline_login_url
        self.assertContains(response, f'class="mdl-button button-login" href="{mitxonline_login_url}"')
        self.assertContains(response, f'class="mdl-button button-signup" href="{mitxonline_login_url}"')
        self.assertNotContains(response, f'href="{reverse("signin")}')

    @ddt.data(
        ({}, '/signin/'),
        ({"MITXONLINE_DIRECT_LOGIN": True}, '/login/mitxonline/'),
    )
    @ddt.unpack
    def test_coupon_toast_links(self, features, expected_url):
        """
        Verify that the coupon toast links follow the MITXONLINE_DIRECT_LOGIN flag and carry the coupon
        destination, so the learner comes back to the dashboard with the coupon after signing in
        """
        with self.settings(FEATURES=features):
            response = self.client.get('/?next=/dashboard%3Fcoupon%3DABC')
        href = f'{expected_url}?next=%2Fdashboard%3Fcoupon%3DABC'
        self.assertContains(response, f'<a class="mm-minor-action" href="{href}">Sign In</a>')
        self.assertContains(response, f'<a class="mm-minor-action" href="{href}">Create Account</a>')

    def test_coupon_toast_links_encode_coupon_code(self):
        """
        Verify that a coupon code with reserved query characters survives the round trip through the login
        """
        with self.settings(FEATURES={"MITXONLINE_DIRECT_LOGIN": True}):
            response = self.client.get('/?next=/dashboard%3Fcoupon%3DSAVE%252B10')
        href = '/login/mitxonline/?next=%2Fdashboard%3Fcoupon%3DSAVE%252B10'
        self.assertContains(response, f'<a class="mm-minor-action" href="{href}">Sign In</a>')
        self.assertContains(response, f'<a class="mm-minor-action" href="{href}">Create Account</a>')

    @ddt.data({}, {"MITXONLINE_DIRECT_LOGIN": True})
    def test_signin_page_offers_only_mitxonline_login(self, features):
        """
        Verify that the sign in page offers the MITx Online login, keeping the destination,
        and no longer offers the edX.org login
        """
        with self.settings(FEATURES=features):
            response = self.client.get(reverse('signin'), {'next': '/dashboard/', 'program': '1'})
        assert response.status_code == status.HTTP_200_OK
        mitxonline_login_url = reverse('social:begin', args=['mitxonline'])
        self.assertContains(response, f'href="{mitxonline_login_url}?next=%2Fdashboard%2F"', count=1)
        self.assertNotContains(response, reverse('social:begin', args=['edxorg']))

    def test_index_context_anonymous(self):
        """
        Assert context values when anonymous
        """
        ga_tracking_id = FuzzyText().fuzz()
        with self.settings(
            GA_TRACKING_ID=ga_tracking_id,
        ), patch('ui.templatetags.render_bundle._get_bundle') as get_bundle:
            response = self.client.get('/')

            bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
            assert set(bundles) == {
                'public',
                'sentry_client',
                'style',
                'style_public',
                'zendesk_widget',
            }

            assert response.context['authenticated'] is False
            assert response.context['username'] == ''
            assert response.context['title'] == HomePage.objects.first().title
            assert response.context['is_public'] is True
            assert response.context['has_zendesk_widget'] is True
            assert response.context['is_staff'] is False
            assert response.context['programs'] == []
            self.assertContains(response, 'Share this page')
            js_settings = json.loads(response.context['js_settings_json'])
            assert js_settings['gaTrackingID'] == ga_tracking_id

    def test_index_context_logged_in_social_auth(self):
        """
        Assert context values when logged in as social auth user
        """
        profile = self.create_and_login_user()
        user = profile.user
        ga_tracking_id = FuzzyText().fuzz()
        with self.settings(
            GA_TRACKING_ID=ga_tracking_id,
        ), patch('ui.templatetags.render_bundle._get_bundle') as get_bundle:
            response = self.client.get('/')

            bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
            assert set(bundles) == {
                'public',
                'sentry_client',
                'style',
                'style_public',
                'zendesk_widget',
            }

            assert response.context['authenticated'] is True
            assert response.context['username'] == user.username
            assert response.context['title'] == HomePage.objects.first().title
            assert response.context['is_public'] is True
            assert response.context['has_zendesk_widget'] is True
            assert response.context['is_staff'] is False
            assert response.context['programs'] == []
            self.assertContains(response, 'Share this page')
            js_settings = json.loads(response.context['js_settings_json'])
            assert js_settings['gaTrackingID'] == ga_tracking_id


    @ddt.data(
        *Role.ASSIGNABLE_ROLES
    )
    def test_index_context_logged_in_staff(self, role):
        """
        Assert context values when logged in as staff for a program
        """
        program = ProgramFactory.create(live=True)
        with mute_signals(post_save):
            profile = ProfileFactory.create()
        Role.objects.create(
            role=role,
            program=program,
            user=profile.user,
        )
        self.client.force_login(profile.user)

        ga_tracking_id = FuzzyText().fuzz()
        with self.settings(
            GA_TRACKING_ID=ga_tracking_id,
        ):
            response = self.client.get('/')
            assert response.context['authenticated'] is True
            assert response.context['username'] == profile.user.username
            assert response.context['title'] == HomePage.objects.first().title
            assert response.context['is_public'] is True
            assert response.context['has_zendesk_widget'] is True
            assert response.context['is_staff'] is True
            assert response.context['programs'] == [
                (program, None),
            ]
            self.assertContains(response, 'Share this page')
            js_settings = json.loads(response.context['js_settings_json'])
            assert js_settings['gaTrackingID'] == ga_tracking_id

    def test_program_order(self):
        """
        Assert that programs are output in id order
        """
        for i in range(10):
            ProgramFactory.create(live=True, title=f"Program {i + 1}")
        response = self.client.get("/")
        content = response.content.decode('utf-8')
        indexes = [content.find(f"Program {i + 1}") for i in range(10)]
        assert indexes == sorted(indexes)


class DashboardTests(ViewsTests):
    """
    Tests for dashboard views
    """
    @override_settings(USE_WEBPACK_DEV_SERVER=False)
    def test_dashboard_settings(self):
        """
        Assert settings we pass to dashboard
        """
        profile = self.create_and_login_user()
        user = profile.user

        ga_tracking_id = FuzzyText().fuzz()
        react_ga_debug = FuzzyText().fuzz()
        edx_base_url = FuzzyText().fuzz()
        mitxonline_base_url = FuzzyText().fuzz()
        mitxonline_url = FuzzyText().fuzz()
        host = FuzzyText().fuzz()
        email_support = FuzzyText().fuzz()
        with self.settings(
            GA_TRACKING_ID=ga_tracking_id,
            REACT_GA_DEBUG=react_ga_debug,
            EDXORG_CALLBACK_URL=edx_base_url,
            MITXONLINE_CALLBACK_URL=mitxonline_base_url,
            MITXONLINE_URL=mitxonline_url,
            WEBPACK_DEV_SERVER_HOST=host,
            EMAIL_SUPPORT=email_support,
            VERSION='0.0.1',
            RAVEN_CONFIG={'dsn': ''},
            OPENSEARCH_DEFAULT_PAGE_SIZE=10,
        ), patch('ui.templatetags.render_bundle._get_bundle') as get_bundle:
            resp = self.client.get(DASHBOARD_URL)

            bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
            assert set(bundles) == {
                'dashboard',
                'sentry_client',
                'style',
                'zendesk_widget',
            }

            js_settings = json.loads(resp.context['js_settings_json'])
            assert js_settings == {
                'gaTrackingID': ga_tracking_id,
                'reactGaDebug': react_ga_debug,
                'user': {
                    'email': user.email,
                    'username': user.username,
                    'first_name': profile.first_name,
                    'last_name': profile.last_name,
                    'preferred_name': profile.preferred_name,
                    "social_auth_providers": ["edxorg", "not_edx"],
                },
                'host': host,
                'edx_base_url': edx_base_url,
                "mitxonline_base_url": mitxonline_base_url,
                "mitxonline_url": mitxonline_url,
                'roles': [],
                'search_url': reverse('search_api', kwargs={"opensearch_url": ""}),
                'support_email': email_support,
                'environment': 'dev',
                'release_version': '0.0.1',
                'sentry_dsn': "",
                'es_page_size': 10,
                'public_path': '/static/bundles/',
                'FEATURES': {
                    'PROGRAM_LEARNERS': False,
                    'PROGRAM_RECORD_LINK': False,
                    'ENABLE_PROGRAM_LETTER': False,
                    'MITXONLINE_DIRECT_LOGIN': False,
                },
                'sign_in_url': reverse('signin'),
            }
            assert resp.context['is_public'] is False
            assert resp.context['has_zendesk_widget'] is True
            assert resp.context['support_email'] == email_support
            self.assertNotContains(resp, 'Share this page')

    def test_roles_setting(self):
        """
        Assert SETTINGS when a user has roles assigned to them
        """
        profile = self.create_and_login_user()

        Role.objects.create(
            program=ProgramFactory.create(),
            user=profile.user,
            role=Role.DEFAULT_ROLE,
        )

        resp = self.client.get(DASHBOARD_URL)
        js_settings = json.loads(resp.context['js_settings_json'])
        assert js_settings['roles'] == [
            {
                'program': role.program.id,
                'role': role.role,
                'permissions': [key for key, value in available_perm_status(profile.user).items() if value is True],
            } for role in profile.user.role_set.all()
        ]

    def test_unauthenticated_user_redirect(self):
        """Verify that an unauthenticated user can't visit '/dashboard'"""
        response = self.client.get(DASHBOARD_URL)
        self.assertRedirects(
            response,
            f"/signin/?next={DASHBOARD_URL}"
        )

    def test_unauthenticated_user_redirect_mitxonline_direct_login(self):
        """
        Verify that an unauthenticated user visiting '/dashboard' goes straight to the MITx Online login
        (LOGIN_URL is set this way in settings when FEATURE_MITXONLINE_DIRECT_LOGIN is on)
        """
        with self.settings(LOGIN_URL="/login/mitxonline/"):
            response = self.client.get(DASHBOARD_URL)
        self.assertRedirects(
            response,
            f"/login/mitxonline/?next={DASHBOARD_URL}",
            fetch_redirect_response=False,
        )

    def test_login_error_redirect_mitxonline_direct_login(self):
        """
        Verify that a failed login still goes to the sign in page, not back to the MITx Online login,
        when LOGIN_URL points at the MITx Online login
        """
        request = RequestFactory().get(reverse('social:complete', args=['mitxonline']))
        request.session = {}
        with self.settings(LOGIN_URL="/login/mitxonline/"):
            request.social_strategy = load_strategy(request)
            redirect_uri = SocialAuthExceptionMiddleware(lambda req: None).get_redirect_uri(
                request, AuthFailed('mitxonline', 'failed')
            )
        assert redirect_uri == reverse('signin')

    def test_js_settings_mitxonline_direct_login(self):
        """Verify that the React pages get the sign in URL and the MITXONLINE_DIRECT_LOGIN flag"""
        self.create_and_login_user()
        with self.settings(FEATURES={"MITXONLINE_DIRECT_LOGIN": True}):
            response = self.client.get(DASHBOARD_URL)
        js_settings = json.loads(response.context['js_settings_json'])
        assert js_settings['sign_in_url'] == reverse('social:begin', args=['mitxonline'])
        assert js_settings['FEATURES']['MITXONLINE_DIRECT_LOGIN'] is True

    def test_authenticated_user_doesnt_redirect(self):
        """Verify that we let an authenticated user through to '/dashboard'"""
        self.create_and_login_user()
        response = self.client.get(DASHBOARD_URL)
        self.assertContains(
            response,
            "MicroMasters",
            status_code=200
        )


class HandlerTests(ViewsTests):
    """
    Tests for 404 and 500 handlers
    """
    def test_404_error_context_logged_in(self):
        """
        Assert context values for 404 error page when logged in
        """
        with mute_signals(post_save):
            profile = self.create_and_login_user()
            self.client.force_login(profile.user)

        # case with specific page
        with override_settings(EMAIL_SUPPORT='support'):
            with patch('ui.templatetags.render_bundle._get_bundle') as get_bundle:
                response = self.client.get('/404/')
                assert response.context['authenticated'] is True
                assert response.context['name'] == profile.preferred_name
                assert response.context['support_email'] == 'support'
                assert response.context['is_public'] is True
                assert response.context['has_zendesk_widget'] is True
                self.assertContains(response, 'Share this page', status_code=status.HTTP_404_NOT_FOUND)
                bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
                assert set(bundles) == {
                    'public',
                    'sentry_client',
                    'style',
                    'style_public',
                    'zendesk_widget',
                }

            # case with a fake page
            with self.settings(DEBUG=False), patch('ui.templatetags.render_bundle._get_bundle') as get_bundle:
                response = self.client.get('/gfh0o4n8741387jfmnub134fn348fr38f348f/')
                assert response.context['authenticated'] is True
                assert response.context['name'] == profile.preferred_name
                assert response.context['support_email'] == 'support'
                assert response.context['is_public'] is True
                assert response.context['has_zendesk_widget'] is True
                self.assertContains(response, 'Share this page', status_code=status.HTTP_404_NOT_FOUND)
                bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
                assert set(bundles) == {
                    'public',
                    'sentry_client',
                    'style',
                    'style_public',
                    'zendesk_widget',
                }

    def test_404_error_context_logged_out(self):
        """
        Assert context values for 404 error page when logged out
        """
        # case with specific page
        with patch('ui.templatetags.render_bundle._get_bundle') as get_bundle:
            response = self.client.get('/404/')
            assert response.context['authenticated'] is False
            assert response.context['name'] == ""
            assert response.context['is_public'] is True
            assert response.context['has_zendesk_widget'] is True
            self.assertContains(response, 'Share this page', status_code=status.HTTP_404_NOT_FOUND)
            bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
            assert set(bundles) == {
                'public',
                'sentry_client',
                'style',
                'style_public',
                'zendesk_widget',
            }

        # case with a fake page
        with self.settings(DEBUG=False), patch('ui.templatetags.render_bundle._get_bundle') as get_bundle:
            response = self.client.get('/gfh0o4n8741387jfmnub134fn348fr38f348f/')
            assert response.context['authenticated'] is False
            assert response.context['name'] == ""
            assert response.context['is_public'] is True
            assert response.context['has_zendesk_widget'] is True
            self.assertContains(response, 'Share this page', status_code=status.HTTP_404_NOT_FOUND)
            bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
            assert set(bundles) == {
                'public',
                'sentry_client',
                'style',
                'style_public',
                'zendesk_widget',
            }

    def test_500_error_context_logged_in(self):
        """
        Assert context values for 500 error page when logged in
        """
        with mute_signals(post_save):
            profile = self.create_and_login_user()
            self.client.force_login(profile.user)

        with override_settings(EMAIL_SUPPORT='support'), patch(
            'ui.templatetags.render_bundle._get_bundle'
        ) as get_bundle:
            response = self.client.get('/500/')
            assert response.context['authenticated'] is True
            assert response.context['name'] == profile.preferred_name
            assert response.context['support_email'] == 'support'
            assert response.context['is_public'] is True
            assert response.context['has_zendesk_widget'] is True
            self.assertContains(response, 'Share this page', status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
            bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
            assert set(bundles) == {
                'public',
                'sentry_client',
                'style',
                'style_public',
                'zendesk_widget',
            }

    def test_500_error_context_logged_out(self):
        """
        Assert context values for 500 error page when logged out
        """
        # case with specific page
        with patch('ui.templatetags.render_bundle._get_bundle') as get_bundle:
            response = self.client.get('/500/')
            assert response.context['authenticated'] is False
            assert response.context['name'] == ""
            assert response.context['is_public'] is True
            assert response.context['has_zendesk_widget'] is True
            self.assertContains(response, 'Share this page', status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
            bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
            assert set(bundles) == {
                'public',
                'sentry_client',
                'style',
                'style_public',
                'zendesk_widget',
            }


@ddt.ddt
class TestProgramPage(ViewsTests):
    """
    Test that the ProgramPage view work as expected.
    """
    def setUp(self):
        super().setUp()
        homepage = HomePage.objects.first()
        # program_page.html hides the sign-in links for some program ids (1, 2, 4, 5), so use one it doesn't
        program = ProgramFactory.create(id=100, title="Test Program Title", live=True)
        self.program_page = ProgramPage(program=program, title="Test Program")
        homepage.add_child(instance=self.program_page)
        self.program_page.save_revision().publish()

    def test_bundles(self):
        """
        Assert javascript files rendered on program page
        """
        with patch('ui.templatetags.render_bundle._get_bundle') as get_bundle:
            self.client.get(self.program_page.url)

        bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
        assert set(bundles) == {
            'public',
            'sentry_client',
            'style',
            'style_public',
            'zendesk_widget',
        }

    def test_context_anonymous(self):
        """
        Assert context values when anonymous which are different than for the logged in user
        """
        response = self.client.get(self.program_page.url)
        assert response.context['authenticated'] is False
        assert response.context['username'] == ''
        assert response.context['is_staff'] is False
        js_settings = json.loads(response.context['js_settings_json'])
        assert js_settings['user'] is None

    @ddt.data(
        *Role.ASSIGNABLE_ROLES
    )
    def test_context_has_role(self, role):
        """
        Assert context values when staff or instructor which are different than for regular logged in user
        """
        with mute_signals(post_save):
            profile = ProfileFactory.create()
        Role.objects.create(
            role=role,
            program=self.program_page.program,
            user=profile.user,
        )
        self.client.force_login(profile.user)
        response = self.client.get(self.program_page.url)
        assert response.context['authenticated'] is True
        assert response.context['username'] == profile.user.username
        assert response.context['is_staff'] is True

    def test_context(self):
        """
        Assert context values for logged in user
        """
        with mute_signals(post_save):
            profile = ProfileFactory.create()
        self.client.force_login(profile.user)

        # ProgramFaculty and ProgramCourse are asserted via ProgramPageSerializer below
        FacultyFactory.create_batch(3, program_page=self.program_page)
        courses = self.program_page.program.course_set.all()
        ProgramCourseFactory.create_batch(
            len(courses), program_page=self.program_page, course=Iterator(courses)
        )

        ga_tracking_id = FuzzyText().fuzz()
        with self.settings(
            GA_TRACKING_ID=ga_tracking_id,
            ENVIRONMENT='environment',
            VERSION='version',
            WEBPACK_DEV_SERVER_HOST='testserver',
        ):
            response = self.client.get(self.program_page.url)
            assert response.context['authenticated'] is True
            assert response.context['username'] == profile.user.username
            assert response.context['title'] == self.program_page.title
            assert response.context['is_public'] is True
            assert response.context['has_zendesk_widget'] is True
            assert response.context['is_staff'] is False
            self.assertContains(response, 'Share this page')
            js_settings = json.loads(response.context['js_settings_json'])
            assert js_settings == {
                'gaTrackingID': ga_tracking_id,
                'environment': 'environment',
                'sentry_dsn': "",
                'host': 'testserver',
                'release_version': 'version',
                'user': serialize_maybe_user(profile.user),
                'program': ProgramPageSerializer(self.program_page).data,
            }

    def test_info_links(self):
        """
        If present, info links should be displayed
        """
        info_links = InfoLinksFactory.create_batch(3, program_page=self.program_page)
        response = self.client.get(self.program_page.url)
        for info_link in info_links:
            self.assertContains(response, info_link.title_url)

    def test_semester_date(self):
        """
        If present, semester data should be displayed
        """
        semester_dates = SemesterDateFactory.create_batch(3, program_page=self.program_page)
        response = self.client.get(self.program_page.url)
        for semester_date in semester_dates:
            self.assertContains(response, semester_date.semester_name)

    def test_login_button(self):
        """Verify that we see a login button"""
        CourseFactory.create(program=self.program_page.program)
        response = self.client.get(self.program_page.url)
        self.assertContains(response, "Create Account")

    def test_create_account_links_to_signin_page(self):
        """Verify that the hero buttons link to the MicroMasters sign in page with the program by default"""
        response = self.client.get(self.program_page.url)
        self.assertContains(response, f'href="{reverse("signin")}?program={self.program_page.program.id}"', count=2)

    def test_create_account_links_to_mitxonline_login(self):
        """Verify that the header and hero buttons start the MITx Online login when the MITXONLINE_DIRECT_LOGIN flag is set"""
        with self.settings(FEATURES={"MITXONLINE_DIRECT_LOGIN": True}):
            response = self.client.get(self.program_page.url)
        self.assertContains(response, f'href="{reverse("social:begin", args=["mitxonline"])}"', count=4)
        self.assertNotContains(response, f'href="{reverse("signin")}')

    def test_program_thumbnail_default(self):
        """Verify that a default thumbnail shows up for a live program"""
        self.create_and_login_user()

        default_image = 'images/course-thumbnail.png'
        # the default image should not show up if no program is live
        program = self.program_page.program
        program.live = False
        program.save()
        resp = self.client.get('/')
        self.assertNotIn(default_image, resp)

        # default image should show up if a program is live and no thumbnail image was set
        program.live = True
        program.save()
        resp = self.client.get('/')
        self.assertContains(resp, default_image)

    def test_program_thumbnail(self):
        """Verify that a thumbnail shows up if specified for a ProgramPage"""
        self.create_and_login_user()

        image = Image.objects.create(title='Test image',
                                     file=get_test_image_file())

        self.program_page.thumbnail_image = image
        self.program_page.save()

        resp = self.client.get('/')
        self.assertContains(resp, image.get_rendition('fill-690x530').url)

    def test_course_listing(self):
        """
        Verify that courses are being serialized to JS in the correct order
        """
        # Create several courses in the program
        courses = [
            CourseFactory.create(
                program=self.program_page.program,
                position_in_program=i,
            )
            for i in range(5)
        ]
        # render the page
        response = self.client.get(self.program_page.url)
        js_settings = json.loads(response.context['js_settings_json'])
        # check that the courses are in the response
        self.assertIn("program", js_settings)
        self.assertIn("courses", js_settings["program"])
        self.assertEqual(len(js_settings["program"]["courses"]), 5)
        # check that they're in the correct order
        for course, js_course in zip(courses, js_settings["program"]["courses"]):
            self.assertEqual(course.title, js_course["title"])
            self.assertEqual(course.description, js_course["description"])
            self.assertEqual(course.url, js_course["url"])

    def test_no_courses(self):
        """
        Verify that no courses result in a different button
        """
        program_subscribe_link = "https://fakeurl.com"
        self.program_page.program_subscribe_link = program_subscribe_link
        self.program_page.save()

        response = self.client.get(self.program_page.url)
        js_settings = json.loads(response.context['js_settings_json'])
        self.assertIn("program", js_settings)
        self.assertIn("courses", js_settings["program"])
        self.assertEqual(len(js_settings["program"]["courses"]), 0)
        self.assertContains(response, "LEARN MORE")
        self.assertContains(response, program_subscribe_link)


# pylint: disable=too-many-locals
@override_settings(USE_WEBPACK_DEV_SERVER=False)
class TestUsersPage(ViewsTests):
    """
    Tests for user page
    """

    def test_users_logged_in(self):
        """
        Assert settings we pass to dashboard
        """
        profile = self.create_and_login_user()
        user = profile.user
        username = user.username

        ga_tracking_id = FuzzyText().fuzz()
        react_ga_debug = FuzzyText().fuzz()
        edx_base_url = FuzzyText().fuzz()
        mitxonline_base_url = FuzzyText().fuzz()
        mitxonline_url = FuzzyText().fuzz()
        host = FuzzyText().fuzz()
        email_support = FuzzyText().fuzz()
        with self.settings(
            GA_TRACKING_ID=ga_tracking_id,
            REACT_GA_DEBUG=react_ga_debug,
            EDXORG_CALLBACK_URL=edx_base_url,
            MITXONLINE_CALLBACK_URL=mitxonline_base_url,
            MITXONLINE_URL=mitxonline_url,
            WEBPACK_DEV_SERVER_HOST=host,
            EMAIL_SUPPORT=email_support,
            VERSION='0.0.1',
            RAVEN_CONFIG={'dsn': ''},
            OPENSEARCH_DEFAULT_PAGE_SIZE=10,
        ):
            # Mock has_permission so we don't worry about testing permissions here
            has_permission = Mock(return_value=True)
            with patch(
                'profiles.permissions.CanSeeIfNotPrivate.has_permission',
                has_permission,
            ), patch('ui.templatetags.render_bundle._get_bundle') as get_bundle:
                resp = self.client.get(reverse('ui-users', kwargs={'user': username}))
                assert resp.status_code == 200
                assert resp.context['is_public'] is False
                assert resp.context['has_zendesk_widget'] is True
                self.assertNotContains(resp, 'Share this page')
                js_settings = json.loads(resp.context['js_settings_json'])
                assert js_settings == {
                    'gaTrackingID': ga_tracking_id,
                    'reactGaDebug': react_ga_debug,
                    'user': {
                        'email': user.email,
                        'username': username,
                        'first_name': profile.first_name,
                        'last_name': profile.last_name,
                        'preferred_name': profile.preferred_name,
                        "social_auth_providers": ["edxorg", "not_edx"],
                    },
                    'host': host,
                    'edx_base_url': edx_base_url,
                    "mitxonline_base_url": mitxonline_base_url,
                    "mitxonline_url": mitxonline_url,
                    'roles': [],
                    'search_url': reverse('search_api', kwargs={"opensearch_url": ""}),
                    'support_email': email_support,
                    'environment': 'dev',
                    'release_version': '0.0.1',
                    'sentry_dsn': "",
                    'es_page_size': 10,
                    'public_path': '/static/bundles/',
                    'FEATURES': {
                        'PROGRAM_LEARNERS': False,
                        'PROGRAM_RECORD_LINK': False,
                        'ENABLE_PROGRAM_LETTER': False,
                        'MITXONLINE_DIRECT_LOGIN': False,
                    },
                    'sign_in_url': reverse('signin'),
                }
                assert has_permission.called

                bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
                assert set(bundles) == {
                    'dashboard',
                    'sentry_client',
                    'style',
                    'zendesk_widget',
                }

    def test_users_anonymous(self):
        """
        Assert settings we pass to dashboard
        """
        profile = self.create_and_login_user()
        user = profile.user
        self.client.logout()
        username = user.username

        ga_tracking_id = FuzzyText().fuzz()
        react_ga_debug = FuzzyText().fuzz()
        edx_base_url = FuzzyText().fuzz()
        mitxonline_base_url = FuzzyText().fuzz()
        mitxonline_url = FuzzyText().fuzz()
        host = FuzzyText().fuzz()
        email_support = FuzzyText().fuzz()
        with self.settings(
            GA_TRACKING_ID=ga_tracking_id,
            REACT_GA_DEBUG=react_ga_debug,
            EDXORG_CALLBACK_URL=edx_base_url,
            MITXONLINE_CALLBACK_URL=mitxonline_base_url,
            MITXONLINE_URL=mitxonline_url,
            WEBPACK_DEV_SERVER_HOST=host,
            EMAIL_SUPPORT=email_support,
            VERSION='0.0.1',
            RAVEN_CONFIG={'dsn': ''},
            OPENSEARCH_DEFAULT_PAGE_SIZE=10,
        ):
            # Mock has_permission so we don't worry about testing permissions here
            has_permission = Mock(return_value=True)
            with patch(
                'profiles.permissions.CanSeeIfNotPrivate.has_permission',
                has_permission,
            ), patch('ui.templatetags.render_bundle._get_bundle') as get_bundle:
                resp = self.client.get(reverse('ui-users', kwargs={'user': username}))
                assert resp.status_code == 200
                assert resp.context['is_public'] is False
                assert resp.context['has_zendesk_widget'] is True
                self.assertNotContains(resp, 'Share this page')
                js_settings = json.loads(resp.context['js_settings_json'])
                assert js_settings == {
                    'gaTrackingID': ga_tracking_id,
                    'reactGaDebug': react_ga_debug,
                    'user': None,
                    'host': host,
                    'edx_base_url': edx_base_url,
                    "mitxonline_base_url": mitxonline_base_url,
                    "mitxonline_url": mitxonline_url,
                    'roles': [],
                    'search_url': reverse('search_api', kwargs={"opensearch_url": ""}),
                    'support_email': email_support,
                    'environment': 'dev',
                    'release_version': '0.0.1',
                    'sentry_dsn': "",
                    'es_page_size': 10,
                    'public_path': '/static/bundles/',
                    'FEATURES': {
                        'PROGRAM_LEARNERS': False,
                        'PROGRAM_RECORD_LINK': False,
                        'ENABLE_PROGRAM_LETTER': False,
                        'MITXONLINE_DIRECT_LOGIN': False,
                    },
                    'sign_in_url': reverse('signin'),
                }
                assert has_permission.called

                bundles = [bundle[0][1] for bundle in get_bundle.call_args_list]
                assert set(bundles) == {
                    'dashboard',
                    'sentry_client',
                    'style',
                    'zendesk_widget',
                }

    def test_users_404(self):
        """
        Assert that if we look at a user we don't have permission to see, we get a 404
        """
        resp = self.client.get(
            reverse('ui-users', kwargs={'user': 'missing'})
        )
        assert resp.status_code == 404

    def test_users_index_logged_in(self):
        """
        Assert that a logged in user gets a 200 going to /learner/
        """
        self.create_and_login_user()
        resp = self.client.get(reverse('ui-users'))
        # We don't actually direct here, that happens via react-router
        assert resp.status_code == 200

    def test_users_index_anonymous(self):
        """
        Assert that an anonymous user gets a 404 going to /learner/
        """
        resp = self.client.get(reverse('ui-users'))
        assert resp.status_code == 404


@ddt.ddt
@override_settings(
    MITXONLINE_BASE_URL="https://courses.mitxonline.example.com/",
    SOCIAL_AUTH_MITXONLINE_KEY="mm-client-id",
)
class TestLogout(ViewsTests):
    """Tests for the logout view"""

    def login_with(self, backend):
        """Log a user in as if they had signed in through the given backend"""
        self.create_and_login_user()
        session = self.client.session
        session["social_auth_last_login_backend"] = backend
        session.save()
        # sessions are signed cookies, so the cookie must carry the saved session
        self.client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key

    def test_mitxonline_user_is_sent_to_lms_logout(self):
        """A user who signed in through MITx Online is logged out of the LMS too"""
        self.login_with(BACKEND_MITX_ONLINE)
        resp = self.client.get(reverse("logout"))
        assert resp.status_code == 302
        url = urlparse(resp.url)
        assert f"{url.scheme}://{url.netloc}{url.path}" == (
            "https://courses.mitxonline.example.com/logout"
        )
        assert parse_qs(url.query) == {
            "redirect_url": ["http://testserver/"],
            "client_id": ["mm-client-id"],
        }
        assert "_auth_user_id" not in self.client.session

    @ddt.data("https://courses.mitxonline.example.com", "https://courses.mitxonline.example.com/")
    def test_lms_logout_url_with_or_without_trailing_slash(self, base_url):
        """The LMS logout URL is at the LMS root, like the login URLs, whatever the trailing slash"""
        self.login_with(BACKEND_MITX_ONLINE)
        with self.settings(MITXONLINE_BASE_URL=base_url):
            resp = self.client.get(reverse("logout"))
        assert resp.url.startswith("https://courses.mitxonline.example.com/logout?")

    @ddt.data(BACKEND_EDX_ORG, None)
    def test_other_users_go_home(self, backend):
        """Users who did not sign in through MITx Online are sent to the home page"""
        if backend:
            self.login_with(backend)
        else:
            self.create_and_login_user()
        resp = self.client.get(reverse("logout"))
        assert resp.status_code == 302
        assert resp.url == "/"
        assert "_auth_user_id" not in self.client.session

    @override_settings(MITXONLINE_BASE_URL="")
    def test_no_mitxonline_url(self):
        """Without a MITx Online URL the user is sent to the home page"""
        self.login_with(BACKEND_MITX_ONLINE)
        resp = self.client.get(reverse("logout"))
        assert resp.url == "/"

    def test_anonymous(self):
        """An anonymous user is sent to the home page"""
        resp = self.client.get(reverse("logout"))
        assert resp.url == "/"
