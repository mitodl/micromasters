"""
APIs for the grades app
"""
import logging
from collections import namedtuple

from django.contrib.auth import get_user_model
from django_redis import get_redis_connection

from backends.constants import SYNCED_COURSEWARE_BACKENDS
from courses.models import ElectivesSet
from dashboard.api_edx_cache import CachedEdxDataApi, CachedEdxUserData
from dashboard.models import (CachedCurrentGrade, CachedEnrollment,
                              UserCacheRefreshTime)
from dashboard.utils import get_mmtrack
from grades.constants import COURSE_GRADE_WEIGHT, EXAM_GRADE_WEIGHT
from grades.exceptions import (FinalGradeUnavailableException,
                               FreezeGradeFailedException)
from grades.models import (CombinedFinalGrade, FinalGrade, FinalGradeStatus,
                           MicromastersProgramCertificate,
                           MicromastersProgramCommendation, ProctoredExamGrade)

User = get_user_model()

CACHE_KEY_FAILED_USERS_BASE_STR = "failed_users_{0}"

# edX certificate statuses that turn into another status once the certificate is created
PENDING_CERTIFICATE_STATUSES = ['generating', 'regenerating']

log = logging.getLogger(__name__)

UserFinalGrade = namedtuple('UserFinalGrade', ['grade', 'passed', 'payed_on_edx'])


def _compute_grade_for_fa(user_edx_run_data):
    """
    Gets the final grade for an user enrolled in the course run that is part of a financial aid program.

    Args:
        user_edx_run_data (dashboard.api_edx_cache.UserCachedRunData): the edx cached data for an user in a course run

    Returns:
        UserFinalGrade: a namedtuple of (float, bool,) representing the final grade
            of the user in the course run and whether she passed it
    """
    run_passed = user_edx_run_data.current_grade.passed
    payed_on_edx = user_edx_run_data.enrollment.mode in ['verified', 'honor']
    # making sure the grade is a float
    try:
        grade = float(user_edx_run_data.current_grade.percent)
    except (ValueError, TypeError):
        grade = 0.
    return UserFinalGrade(grade=grade, passed=run_passed, payed_on_edx=payed_on_edx)


def _compute_grade_for_non_fa(user_edx_run_data):
    """
    Gets the final grade for an user enrolled in the
    course run that is part of a non financial aid program.
    If the user has a certificate, she has passed otherwise she has not.

    Args:
        user_edx_run_data (dashboard.api_edx_cache.UserCachedRunData): the edx cached data for an user in a course run

    Returns:
        UserFinalGrade: a namedtuple of (float, bool,) representing the final grade
            of the user in the course run and whether she passed it
    """
    if user_edx_run_data.certificate is not None:
        run_passed = user_edx_run_data.certificate.status == 'downloadable'
        payed_on_edx = user_edx_run_data.certificate.certificate_type in ['honor', 'verified']
    else:
        run_passed = False
        payed_on_edx = user_edx_run_data.enrollment.mode in ['honor', 'verified']
    # making sure the grade is a float
    try:
        grade = float(user_edx_run_data.current_grade.percent)
    except (ValueError, TypeError):
        grade = 0.
    return UserFinalGrade(grade=grade, passed=run_passed, payed_on_edx=payed_on_edx)


def _get_compute_func(course_run):
    """
    Gets the proper function to compute the final grade.

    Currently this implements a very simple logic, but it seems that
    in the near future we could have policies to compute the final grade
    that can be different per program (run?).

    Args:
        course_run (CourseRun): a course run model object

    Returns:
        function: a function to be called to compute the final grade
    """
    return _compute_grade_for_fa if course_run.course.has_exam else _compute_grade_for_non_fa


def get_final_grade(user, course_run):
    """
    Public function to compute final grades for the a user in a course run.

    Args:
        user (User): a django User
        course_run (CourseRun): a course run model object

    Returns:
        UserFinalGrade: a namedtuple of (grade, passed,) representing the final grade
            of the user in the course run and whether she passed it
    """
    # pull the cached data for the user
    user_data = CachedEdxUserData(user, course_run.course.program)
    run_data = user_data.get_run_data(course_run.edx_course_key)
    # pick the right function
    final_grade_func = _get_compute_func(course_run)
    return final_grade_func(run_data)


def get_users_without_frozen_final_grade(course_run):
    """
    Public function to extract all the users that need a final grade freeze for a course run.
    All the users that are enrolled in a course run and have a
    current grade must have frozen final grade.

    Args:
        course_run (CourseRun): a course run model object

    Returns:
        queryset: a queryset of users
    """
    # get the list of users enrolled in the course and have current grade
    users_in_cache = set(CachedEnrollment.get_cached_users(course_run)).intersection(
        set(CachedCurrentGrade.get_cached_users(course_run))
    )
    # get all the users with already frozen final grade
    users_already_processed = set(FinalGrade.get_frozen_users(course_run))
    return User.objects.filter(pk__in=users_in_cache.difference(users_already_processed))


def _may_get_certificate(user, course_run):
    """
    Whether edX.org may have created a certificate for the learner after the last sync.

    Args:
        user (User): a django User
        course_run (CourseRun): a course run model object

    Returns:
        bool: True if the certificate was still being created, or is missing for a paid learner with a passing grade
    """
    run_data = CachedEdxUserData(user, course_run.course.program).get_run_data(course_run.edx_course_key)
    if run_data.certificate is not None:
        return run_data.certificate.status in PENDING_CERTIFICATE_STATUSES
    return run_data.current_grade.passed and run_data.enrollment.mode in ['verified', 'honor']


def is_stored_grade_final(user, course_run):
    """
    Whether the stored grade can be frozen for a course run whose backend is no longer synced (edX.org).

    A grade last synced before the run ended may be from the middle of the course, so it only counts
    if it is already a pass.

    Args:
        user (User): a django User
        course_run (CourseRun): a course run model object

    Returns:
        bool: True if the stored grade can be used as the final grade
    """
    if not CachedCurrentGrade.objects.filter(user=user, course_run=course_run).exists():
        return False
    try:
        final_grade = get_final_grade(user, course_run)
    except (AttributeError, TypeError, ValueError):
        # missing or malformed stored data; anything else (e.g. a database error) may work on the next try
        log.exception('Invalid grade stored for user "%s" in course %s', user.username, course_run.edx_course_key)
        return False
    if final_grade.passed:
        return True
    has_exam = course_run.course.has_exam
    if not has_exam and _may_get_certificate(user, course_run):
        return False
    refreshed = UserCacheRefreshTime.objects.filter(user=user).first()
    if refreshed is None:
        return False
    sync_times = [refreshed.current_grade]
    if not has_exam:
        # without an exam, the certificate decides whether the learner passed (see _compute_grade_for_non_fa)
        sync_times.append(refreshed.certificate)
    ended = course_run.end_date or course_run.freeze_grade_date
    return all(synced_on and synced_on >= ended for synced_on in sync_times)


def freeze_user_final_grade(user, course_run, raise_on_exception=False):
    """
    Public function to freeze final grades for the a user in a course run.

    Args:
        user (User): a django User
        course_run (CourseRun): a course run model object
        raise_on_exception (bool): If true, raise an exception on error. Else create a warning and exit

    Returns:
        FinalGrade: The final grade created, or None if there was an exception but raise_on_exception was False
    """
    # no need to do anything if the course run is not ready
    if not course_run.can_freeze_grades:
        if not raise_on_exception:
            log.info(
                'The grade for user "%s" course "%s" cannot be frozen yet',
                user.username, course_run.edx_course_key
            )
            return None
        else:
            raise FreezeGradeFailedException(
                f'The grade for user "{user.username}" course "{course_run.edx_course_key}" cannot be frozen yet'
            )
    # update one last time the user's certificates and current grades
    try:
        CachedEdxDataApi.update_all_cached_grade_data(user, course_run.courseware_backend)
    except Exception as ex:  # pylint: disable=broad-except
        con = get_redis_connection("redis")
        con.lpush(CACHE_KEY_FAILED_USERS_BASE_STR.format(course_run.edx_course_key), user.id)
        if not raise_on_exception:
            log.exception(
                'Impossible to refresh the edX cache for user "%s" in course %s',
                user.username,
                course_run.edx_course_key
            )
            return None
        else:
            raise FreezeGradeFailedException(
                f'Impossible to refresh the edX cache for user "{user.username}" in course {course_run.edx_course_key}'
            ) from ex
    if course_run.courseware_backend not in SYNCED_COURSEWARE_BACKENDS and not is_stored_grade_final(user, course_run):
        message = f'No usable final grade stored for user "{user.username}" in course {course_run.edx_course_key}'
        if raise_on_exception:
            raise FinalGradeUnavailableException(message)
        log.info(message)
        # lets the freeze task complete the run without this user
        con = get_redis_connection("redis")
        con.lpush(CACHE_KEY_FAILED_USERS_BASE_STR.format(course_run.edx_course_key), user.id)
        return None
    # get the final grade for the user in the program
    try:
        final_grade = get_final_grade(user, course_run)
    except Exception as ex:  # pylint: disable=broad-except
        # If user doesn't have a grade no need to freeze
        con = get_redis_connection("redis")
        con.lpush(CACHE_KEY_FAILED_USERS_BASE_STR.format(course_run.edx_course_key), user.id)
        if not raise_on_exception:
            log.exception(
                'Impossible to get final grade for user "%s" in course %s', user.username, course_run.edx_course_key)
            return None
        else:
            raise FreezeGradeFailedException(
                f'Impossible to get final grade for user "{user.username}" in course {course_run.edx_course_key}'
            ) from ex
    # the final grade at this point should not exists, but putting a `get_or_create`
    # should solve the problem when the function is called synchronously from the dashboard REST API multiple times
    final_grade_obj, _ = FinalGrade.objects.get_or_create(
        user=user,
        course_run=course_run,
        grade=final_grade.grade,
        passed=final_grade.passed,
        status=FinalGradeStatus.COMPLETE,
        course_run_paid_on_edx=final_grade.payed_on_edx
    )
    return final_grade_obj


def generate_program_certificate(user, program):
    """
    Create a program certificate if the user has a MM course certificate
    for each course in the program

    Args:
        user (User): a Django user.
        program (programs.models.Program): program where the user is enrolled.
    """

    if MicromastersProgramCertificate.objects.filter(user=user, program=program).exists():
        log.warning('User [%s] already has a certificate for program [%s]', user, program)
        return
    if completed_program(user, program):
        MicromastersProgramCertificate.objects.create(user=user, program=program)
        log.info(
            'Created MM program certificate for [%s] in program [%s]',
            user.username,
            program.title
        )


def completed_program(user, program):
    """
    Check if the user passed all required courses and satisfied all elective
    requirements.

    Args:
        user (User): a Django user.
        program (programs.models.Program): program where the user is enrolled.

    Returns:
        bool: if user passed all requirements to complete the program
    """
    mmtrack = get_mmtrack(user, program)
    for electives_set in ElectivesSet.objects.filter(program=program):
        elective_courses_id = set(electives_set.electivecourse_set.all().values_list('course__id', flat=True))

        # each elective set should be fulfilled
        if electives_set.required_number > mmtrack.get_number_of_passed_courses(elective_courses_id):
            return False

    # filtering out the courses that are not elective
    core_courses_ids = set(program.course_set.filter(electivecourse=None).values_list('id', flat=True))

    # checking all core courses are passed
    if len(core_courses_ids) > mmtrack.get_number_of_passed_courses(core_courses_ids):
        return False

    return True


def generate_program_letter(user, program):
    """
    Create a program letter based on:

    1. If the program is Financial Assistance based and the user has a certificate for that program.
    2. If a program is not Financial Assistance based and the user has completed the program e.g. The user has
       an MM course certificate (Completed course) for required courses in the program.

    Args:
        user (User): a Django user.
        program (programs.models.Program): program where the user is enrolled.
    """
    if MicromastersProgramCommendation.objects.filter(user=user, program=program, is_active=True).exists():
        log.info('User [%s] already has a letter for program [%s]', user, program)
        return

    if completed_program(user, program):
        _, created = MicromastersProgramCommendation.objects.update_or_create(user=user, program=program,
                                                                              defaults={"is_active": True})
        log.info(
            '[%s] MM program letter for [%s] in program [%s]',
            'Created' if created else 'Activated',
            user.username,
            program.title
        )


def update_or_create_combined_final_grade(user, course):
    """
    Update or create CombinedFinalGrade

    Args:
        user (User): a django User
        course (Course): a course model object
    """
    if not course.has_exam:
        return
    mmtrack = get_mmtrack(user, course.program)
    final_grade = mmtrack.get_best_final_grade_for_course(course)
    if final_grade is None:
        log.warning('User [%s] does not have a final for course [%s]', user, course)
        return

    best_exam = mmtrack.get_best_proctored_exam_grade(course)
    if best_exam is None:
        log.warning('User [%s] does not have a passing exam grade for course [%s]', user, course)
        return

    calculated_grade = round(final_grade.grade_percent * COURSE_GRADE_WEIGHT + best_exam.score * EXAM_GRADE_WEIGHT, 1)
    combined_grade, _ = CombinedFinalGrade.objects.update_or_create(
        user=user,
        course=course,
        defaults={'grade': calculated_grade}
    )
    combined_grade.save_and_log(None)


def update_existing_combined_final_grade_for_exam_run(exam_run):
    """
    Given an exam run, find all users with combined grades and
     exam grades for this exam run and update them

    Args:
        exam_run (ExamRun): an exam run that was updated
    """
    users_with_grade = set(CombinedFinalGrade.objects.filter(course=exam_run.course).values_list('user', flat=True))
    exam_grades = ProctoredExamGrade.objects.filter(
        exam_run=exam_run, user_id__in=users_with_grade
    ).select_related('user')

    for exam_grade in exam_grades:
        update_or_create_combined_final_grade(exam_grade.user, exam_run.course)
