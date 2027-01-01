"""
Tests for ui context processors
"""
import pytest
from django.test import RequestFactory
from django.urls import reverse

from ui.context_processors import sign_in


@pytest.mark.parametrize("features,expected_flag,expected_url_name,expected_url_args", [
    ({}, False, "signin", None),
    ({"MITXONLINE_DIRECT_LOGIN": False}, False, "signin", None),
    ({"MITXONLINE_DIRECT_LOGIN": True}, True, "social:begin", ["mitxonline"]),
])
def test_sign_in(settings, features, expected_flag, expected_url_name, expected_url_args):
    """sign_in should start the MITx Online login only when the MITXONLINE_DIRECT_LOGIN flag is set"""
    settings.FEATURES = features
    assert sign_in(RequestFactory().get('/')) == {
        "MITXONLINE_DIRECT_LOGIN": expected_flag,
        "SIGN_IN_URL": reverse(expected_url_name, args=expected_url_args),
    }
