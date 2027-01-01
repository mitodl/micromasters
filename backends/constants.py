"""backend related constants"""

# courseware backend constants
from micromasters.settings import MITXONLINE_CALLBACK_URL

BACKEND_EDX_ORG = 'edxorg'
BACKEND_MITX_ONLINE = 'mitxonline'
COURSEWARE_BACKENDS = [
    BACKEND_MITX_ONLINE,
    BACKEND_EDX_ORG,
]
# edX.org revoked the MicroMasters OAuth client, so its data is no longer refreshed:
# the enrollments, certificates and grades already stored for it are final.
SYNCED_COURSEWARE_BACKENDS = [
    BACKEND_MITX_ONLINE,
]
# edX.org course and certificate pages that links to edX.org-era course runs point at
EDXORG_URL = 'https://courses.edx.org/'
COURSEWARE_BACKEND_URL = {
    BACKEND_MITX_ONLINE: MITXONLINE_CALLBACK_URL,
    BACKEND_EDX_ORG: EDXORG_URL,
}
