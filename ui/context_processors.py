"""
context processors for ui
"""
from django.conf import settings
from django.urls import reverse

# pylint: disable=unused-argument


def api_keys(request):
    """
    Pass a `APIKEYS` dictionary into the template context, which holds
    IDs and secret keys for the various APIs used in this project.
    """
    return {
        "APIKEYS": {
            "GOOGLE": settings.GOOGLE_API_KEY,
            "GOOGLE_ANALYTICS": settings.GA_TRACKING_ID,
            "GOOGLE_ADWORDS": settings.ADWORDS_CONVERSION_ID,
            "GOOGLE_TAG_MANAGER": settings.GTM_CONTAINER_ID,
            "SMARTLOOK": settings.SL_TRACKING_ID,
        }
    }


def do_not_track(request):
    """
    Detect the "Do Not Track" HTTP header: http://donottrack.us
    """
    dnt = request.headers.get("dnt", None)
    # if dnt is "1", the user does not wish to be tracked
    # if dnt is "0", the user explicitly consents to be tracked
    # if dnt is not set, the user hasn't stated a preference
    return {
        "DO_NOT_TRACK": dnt == "1"
    }


def sign_in(request):
    """
    Pass the URL used by the public "Sign In" / "Create Account" buttons into the
    template context. When the `FEATURE_MITXONLINE_DIRECT_LOGIN` flag is set, those
    buttons start the MITx Online login directly (which signs users in with their
    MIT Learn account) instead of linking to the sign in page with the edX option.
    The sign in page and the edX backend stay in place, so learners can still use
    them (e.g. to view program letters).
    """
    mitxonline_direct_login = bool(settings.FEATURES.get("MITXONLINE_DIRECT_LOGIN", False))
    return {
        "MITXONLINE_DIRECT_LOGIN": mitxonline_direct_login,
        "SIGN_IN_URL": (
            reverse("social:begin", args=["mitxonline"]) if mitxonline_direct_login else reverse("signin")
        ),
    }
