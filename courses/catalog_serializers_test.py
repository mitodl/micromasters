"""Tests for the catalog serializers"""
from datetime import timedelta

import pytest

from backends.constants import BACKEND_EDX_ORG, BACKEND_MITX_ONLINE
from cms.factories import ProgramPageFactory
from cms.models import ProgramFaculty
from courses.catalog_serializers import CatalogProgramSerializer
from courses.factories import CourseFactory, CourseRunFactory, ProgramFactory
from micromasters.utils import now_in_utc


@pytest.mark.django_db
@pytest.mark.usefixtures("mocked_opensearch")
@pytest.mark.parametrize("has_page", [True, False])
@pytest.mark.parametrize("has_thumbnail", [True, False])
def test_catalog_program_serializer(has_page, has_thumbnail):
    """Tests that the catalog serializer returns a correct data structure"""
    page = ProgramPageFactory.create(has_thumbnail=has_thumbnail) if has_page else None
    program = page.program if page else ProgramFactory.create()
    courses = CourseFactory.create_batch(3, program=program)
    for course in courses:
        CourseRunFactory.create_batch(2, course=course, courseware_backend=BACKEND_MITX_ONLINE)
    faculty_name = "faculty"
    if has_page:
        ProgramFaculty.objects.create(
            program_page=page,
            name=faculty_name,
        )
    serialized = CatalogProgramSerializer(program).data
    # coerce OrderedDict objects to dict
    serialized = {
        **serialized,
        "courses": [
            {
                **course,
                "course_runs": [dict(run) for run in course["course_runs"]]
            } for course in serialized["courses"]
        ]
    }
    assert serialized == {
        "id": program.id,
        "title": program.title,
        "programpage_url": page.get_full_url() if has_page else None,
        "thumbnail_url": (
            page.thumbnail_image.get_rendition('fill-300x186').url
            if has_page and has_thumbnail else None
        ),
        "courses": [{
            "id": course.id,
            "edx_key": course.edx_key,
            "position_in_program": course.position_in_program,
            "course_runs": [{
                "id": course_run.id,
                "edx_course_key": course_run.edx_course_key,
            } for course_run in course.courserun_set.all()]
        } for course in courses],
        'topics': [{'name': topic.name} for topic in program.topics.iterator()],
        "instructors": [{"name": faculty_name}] if has_page else [],
        "start_date": courses[0].next_offered_run().start_date,
        "enrollment_start": courses[0].next_offered_run().enrollment_start,
        "end_date": courses[-1].courserun_set.last().end_date,
        "total_price": str(program.price * program.num_required_courses),
    }


@pytest.mark.django_db
@pytest.mark.usefixtures("mocked_opensearch")
def test_catalog_program_dates_skip_edxorg():
    """The program dates only come from runs learners can enroll in, not from edX.org runs"""
    now = now_in_utc()
    course = CourseFactory.create()

    def create_run(backend, start_days):
        """Create an unexpired run"""
        return CourseRunFactory.create(
            course=course,
            courseware_backend=backend,
            start_date=now + timedelta(days=start_days),
            end_date=now + timedelta(days=start_days + 90),
            enrollment_start=now + timedelta(days=start_days - 10),
            enrollment_end=now + timedelta(days=start_days + 20),
        )

    create_run(BACKEND_EDX_ORG, 5)
    create_run(BACKEND_EDX_ORG, 50)
    serialized = CatalogProgramSerializer(course.program).data
    assert [serialized[key] for key in ("start_date", "end_date", "enrollment_start")] == [None, None, None]

    run = create_run(BACKEND_MITX_ONLINE, 20)
    serialized = CatalogProgramSerializer(course.program).data
    assert serialized["start_date"] == run.start_date
    assert serialized["end_date"] == run.end_date
    assert serialized["enrollment_start"] == run.enrollment_start
