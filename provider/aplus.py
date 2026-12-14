import logging
from concurrent.futures import ThreadPoolExecutor
from threading import local
import time
from django.conf import settings
import requests

from django.core.cache import caches as django_caches
from aplus_auth.requests import get as aplus_get
from aplus_auth.payload import Permission, Permissions
from aplus_client.client import AplusTokenClient

from data.models import Exercise, Student, URLKeyField
from provider import tasks
import matcher.tasks as matcher_tasks
import radar.config as config_loaders
from radar.settings import DEBUG, CELERY_DEBUG


POST_KEY = "submission_id"
API_SUBMISSION_URL = "/api/v2/submissions/%(sid)s/"
API_EXERCISE_URL = "/api/v2/exercises/%(eid)s/"
API_SUBMISSION_LIST_URL = API_EXERCISE_URL + "submissions/"
API_COURSE_STUDENTS_URL = "/api/v2/courses/%(cid)s/students/"


logger = logging.getLogger("radar.provider")


class AplusProviderError(Exception):
    pass


def build_api_url(course, path, config=None):
    """Return an absolute API URL for a provider path.

    The A+ client used by Radar expects fully qualified URLs for ``load_data``
    calls. Some callers still pass relative paths (for example
    ``/api/v2/submissions/123/``), so build the absolute URL from the
    configured provider host before forwarding the request.
    """
    if not path:
        return path
    if path.startswith(("http://", "https://")):
        return path

    host = None
    if config is not None:
        host = config.get("host")

    if not host and course is not None:
        try:
            host = config_loaders.provider_config(course.provider).get("host")
        except Exception:
            logger.debug(
                "Could not resolve provider host for course %s while building API URL",
                getattr(course, "key", None),
                exc_info=True,
            )

    if not host:
        return path

    if not path.startswith("/"):
        path = "/" + path
    return host.rstrip("/") + path


def hook(request, course, config):
    """
    Stores the submission id from A+ for further provider work.

    """
    sid = _detect_submission_id(request)
    if sid is None:
        raise AplusProviderError(
            "Received invalid request to A+ submission hook: invalid submission id."
        )
    # Create submission asynchronously but do not match
    submission_url = build_api_url(course, API_SUBMISSION_URL % {"sid": sid}, config=config)
    tasks.create_submission.delay(sid, course.key, submission_url)


def reload(exercise, config, progress_cache_key=None):
    """
    Reload all submissions to given exercise from the A+ API, tokenize sources and match all.
    Deletes all existing submissions to exercise.
    """
    logger.info("Reloading all submissions for exercise %s", exercise)
    # Similarity is no longer valid because there are new matches
    exercise.course.similarity_graph_json = ''
    exercise.course.clusters_json = ''
    exercise.course.save()
    submissions_url = build_api_url(exercise.course, API_SUBMISSION_LIST_URL % {"eid": exercise.key}, config=config)
    # Queue exercise for asynchronous handling,
    # all submissions to this exercise are created in parallel while matching is sequential
    if not DEBUG or CELERY_DEBUG:
        return tasks.reload_exercise_submissions.delay(exercise.id, submissions_url, progress_cache_key)
    return tasks.reload_exercise_submissions(exercise.id, submissions_url, progress_cache_key)


def recompare(exercise, config):
    """
    Clear all comparisons of submissions to given exercise and match all from scratch.
    """
    logger.info("Recomparing all submissions for exercise %s", exercise)
    # Similarity is no longer valid because there are new matches
    exercise.course.similarity_graph_json = ''
    exercise.course.clusters_json = ''
    exercise.course.save()
    # Drop all existing comparisons and queue for recomparison
    exercise.clear_all_matches()
    exercise.touch_all_timestamps()
    if not DEBUG or CELERY_DEBUG:
        matcher_tasks.match_exercise.delay(exercise.id)
    else:
        matcher_tasks.match_exercise(exercise.id)


_api_clients = local()


def get_api_client(course):
    """
    Return this thread's reusable AplusTokenClient of the radar robot user.

    The client is reused across calls instead of built fresh each time so its
    underlying requests.Session keeps its connection pool (TCP/TLS keep-alive)
    alive between requests -- building a new client per submission fetch was
    paying for a fresh handshake on every single request. ``course`` isn't
    used to select the client (a single robot token/session serves every
    course), but is kept in the signature since callers pass it.
    """
    # The client's Session and mutable TTL cache must not be shared across threads.
    if not hasattr(_api_clients, "client"):
        client = AplusTokenClient(settings.APLUS_ROBOT_TOKEN)
        adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32)
        client.session.mount("https://", adapter)
        client.session.mount("http://", adapter)
        _api_clients.client = client
    return _api_clients.client


def _update_course_roster(course, roster_rows):
    students_by_key = {}
    for student_id, full_name in roster_rows:
        if not student_id:
            continue
        key = URLKeyField.safe_version(str(student_id))
        normalized_name = (full_name or "").strip()
        if normalized_name.lower() in {"no name", "no_name", "none"}:
            normalized_name = ""
        if key not in students_by_key:
            students_by_key[key] = normalized_name
        elif normalized_name:
            students_by_key[key] = normalized_name

    Student.objects.bulk_create(
        [
            Student(course=course, key=key, name=name)
            for key, name in students_by_key.items()
        ],
        ignore_conflicts=True,
        batch_size=500,
    )
    students = {
        student.key: student
        for student in course.students.filter(key__in=students_by_key)
    }
    changed_students = []
    for key, name in students_by_key.items():
        student = students.get(key)
        if name and student and student.name != name:
            student.name = name
            changed_students.append(student)
    if changed_students:
        Student.objects.bulk_update(changed_students, ["name"], batch_size=500)
    return len(students_by_key), len(changed_students)


def import_missing_course_metadata(course, refresh=False):
    if course.provider != "a+":
        return

    if refresh:
        def load_exercises():
            started = time.monotonic()
            client = AplusTokenClient(settings.APLUS_ROBOT_TOKEN)
            data = client.load_data(build_api_url(course, course.url), skip_cache=True)
            if data is None:
                raise AplusProviderError("The provider returned no course metadata")
            rows = [
                (
                    URLKeyField.safe_version(str(exercise_data["id"])),
                    exercise_data.get("display_name"),
                    has_submittable_files(exercise_data),
                )
                for exercise_data in submittable_exercises(data.get("exercises", []))
            ]
            fileless_flags = [
                (
                    URLKeyField.safe_version(str(exercise_data["id"])),
                    False,
                )
                for exercise_data in leaf_exercises(data.get("exercises", []))
                if has_submittable_files(exercise_data) is False
            ]
            logger.info(
                "A+ refresh exercises fetched course=%s count=%s seconds=%.3f",
                course.pk, len(rows), time.monotonic() - started,
            )
            return rows, fileless_flags

        def load_roster():
            started = time.monotonic()
            client = AplusTokenClient(settings.APLUS_ROBOT_TOKEN)
            url = build_api_url(course, API_COURSE_STUDENTS_URL % {"cid": course.api_id})
            roster = client.load_data(url, skip_cache=True)
            if roster is None:
                raise AplusProviderError("The provider returned no course roster")
            rows = [
                (roster_student.get("student_id") or roster_student.get("username"), roster_student.get("full_name"))
                for roster_student in roster
            ]
            logger.info(
                "A+ refresh roster fetched course=%s count=%s seconds=%.3f",
                course.pk, len(rows), time.monotonic() - started,
            )
            return rows

        with ThreadPoolExecutor(max_workers=2) as executor:
            exercise_rows = executor.submit(load_exercises)
            roster_rows = executor.submit(load_roster)
            exercise_rows, fileless_flags = exercise_rows.result()
            roster_rows = roster_rows.result()

        update_started = time.monotonic()
        Exercise.objects.bulk_create(
            [
                Exercise(
                    course=course,
                    key=exercise_key,
                    name=exercise_name or exercise_key,
                    accepts_file_submissions=accepts_files,
                )
                for exercise_key, exercise_name, accepts_files in exercise_rows
            ],
            ignore_conflicts=True,
            batch_size=500,
        )
        flags = {
            exercise_key: accepts_files
            for exercise_key, _exercise_name, accepts_files in exercise_rows
        }
        flags.update(fileless_flags)
        if flags:
            existing = list(course.exercises.filter(key__in=flags))
            changed = []
            for exercise in existing:
                accepts_files = flags[exercise.key]
                if exercise.accepts_file_submissions is not accepts_files:
                    exercise.accepts_file_submissions = accepts_files
                    changed.append(exercise)
            if changed:
                Exercise.objects.bulk_update(changed, ["accepts_file_submissions"])

        student_count, renamed_count = _update_course_roster(course, roster_rows)
        logger.info(
            "A+ refresh database updated course=%s exercises=%s students=%s renamed=%s seconds=%.3f",
            course.pk, len(exercise_rows), student_count, renamed_count,
            time.monotonic() - update_started,
        )
        return

    client = get_api_client(course)
    if not course.exercises.exists():
        data = client.load_data(build_api_url(course, course.url))
        if data is None:
            raise AplusProviderError("The provider returned no course metadata")
        for exercise_data in submittable_exercises(data.get("exercises", [])):
            exercise_key = URLKeyField.safe_version(str(exercise_data["id"]))
            Exercise.objects.get_or_create(
                course=course,
                key=exercise_key,
                defaults={"name": exercise_data.get("display_name") or exercise_key},
            )
    if not course.students.exists():
        url = build_api_url(course, API_COURSE_STUDENTS_URL % {"cid": course.api_id})
        roster = client.load_data(url)
        if roster is None:
            raise AplusProviderError("The provider returned no course roster")
        for roster_student in roster:
            student_id = roster_student.get("student_id") or roster_student.get("username")
            if not student_id:
                continue
            course.get_student(str(student_id), name=roster_student.get("full_name"))


def sync_student_names(course):
    """Fill names for existing Radar students from the A+ course roster."""
    students_by_key = {student.key: student for student in course.students.all()}
    url = build_api_url(
        course,
        API_COURSE_STUDENTS_URL % {"cid": course.api_id},
    )
    changed = []
    client = get_api_client(course)

    data = client.load_data(url)
    if data:
        for roster_student in data:
            student_id = roster_student.get("student_id") or roster_student.get("username")
            full_name = (roster_student.get("full_name") or "").strip()
            if full_name.lower() in {"no name", "no_name", "none"}:
                full_name = ""
            student = students_by_key.get(URLKeyField.safe_version(str(student_id)))
            if student and student.name != full_name:
                student.name = full_name
                changed.append(student)

    if changed:
        Student.objects.bulk_update(changed, ["name"])
    return len(changed)



def request_template_content(url, course):
    """
    Attempt to GET exercise template contents from url.
    """
    try:
        logger.debug("Requesting exercise template content from '%s'.", url)
        permissions = Permissions()
        permissions.instances.add(Permission.READ, id=course.api_id)
        response = aplus_get(url, permissions=permissions, timeout=(4, 10))
        response.raise_for_status()
        response_content_type = response.headers.get("Content-Type")
        if response_content_type.find("text/plain") < 0:
            raise requests.exceptions.InvalidHeader(
                "Expected response content with MIME type text/plain but got content type {}".format(
                    response_content_type
                ),
                response=response,
            )
        response.encoding = "utf-8"
        return response.text
    except (
        requests.exceptions.ConnectionError,
        requests.exceptions.ReadTimeout,
        requests.exceptions.HTTPError,
        requests.exceptions.InvalidHeader,
    ) as err:
        logger.error(
            "%s when requesting template contents from %s: %s",
            err.__class__.__name__,
            url,
            err,
        )
        return ''


# FIXME the A+ API does not support fetching submission data containing information about which language
#  was enabled when a submission was posted
# i18n for exercise templates are encoded into the urls, e.g. as:
# "|en:<external url to template in english>|fi:<external url to template in finnish>|"
# Therefore, if i18n exercise template urls are found,
# we use a heuristic to first select the english template and if not available, the finnish template,
# and if not available, fail miserably
def load_exercise_template_from_api_data(exercise_data, course):
    """
    Do a GET request for each exercise template url in exercise, and return the template source of response,
    concatenated with newlines.
    """
    # It is possible to define multiple templates from multiple urls for
    # a single exercise.
    # However, in most cases 'templates' will hold just one url.
    source = ""
    template_urls_str = exercise_data.get("templates", None)
    if template_urls_str:
        template_urls = template_urls_str.split(" ")
        parsed_urls = []
        for template_url in template_urls:
            if template_url.startswith("|"):
                # i18n urls
                lang_prefixes = ("|en:", "|fi:")
                for lang_prefix in lang_prefixes:
                    if lang_prefix in template_url:
                        template_url = template_url.split(lang_prefix, 1)[1]
                        template_url = template_url.split("|", 1)[0]
                        break
                else:
                    raise AplusProviderError(
                        "Unknown exercise template url format: {}, expected i18n urls but did not find any"
                        " language prefixes from '{}'. Complete url was: {}".format(
                            template_url, lang_prefixes, template_urls_str
                        )
                    )
            if template_url:
                parsed_urls.append(template_url)
        template_data = (request_template_content(url, course) for url in parsed_urls)
        # Join all non-empty templates into a single string, separated by newlines.
        # If there is only one non-empty template in template_data,
        # this will simply evaluate to that template, with no extra newline.
        try:
            source = '\n'.join(t for t in template_data if t)
        except Exception as e:
            logger.error(
                "Error while attempting to load exercise template from %s: %s",
                template_urls_str,
                str(e),
            )
            return source
    return source


def load_exercise_template(exercise, config, invalidate_cache=False):
    """
    Get the exercise template source from the A+ API for an Exercise object and return it as a string.
    """
    template_cache = django_caches["exercise_templates"]
    template_source = template_cache.get(exercise.key)
    if template_source is not None:
        if invalidate_cache:
            template_cache.delete(exercise.key)
        else:
            return template_source
    exercise_url = build_api_url(exercise.course, API_EXERCISE_URL % {"eid": exercise.key}, config=config)
    data = get_api_client(exercise.course).load_data(exercise_url)
    if data is None:
        logger.error("A+ API returned None when loading from %s", exercise_url)
        return ""
    template_source = load_exercise_template_from_api_data(data, exercise.course)
    template_cache.set(exercise.key, template_source)
    return template_source


def get_radar_config(exercise_data, course):
    """
    Extract relevant Radar data from an AplusApiDict or None if there is no Radar data.
    """
    exercise_info = exercise_data.get("exercise_info")
    if not exercise_info:
        return None
    radar_config = exercise_info.get("radar")
    if not radar_config:
        return None
    data = {
        "name": exercise_data.get("display_name"),
        "exercise_key": URLKeyField.safe_version(str(exercise_data["id"])),
        "url": exercise_data.get("html_url"),
        "tokenizer": radar_config.get("tokenizer", "skip"),
        "minimum_match_tokens": radar_config.get("minimum_match_tokens") or 15,
        "get_template_source": lambda: load_exercise_template_from_api_data(
            exercise_data, course
        ),
    }
    return data


def leafs_with_radar_config(exercises, course):
    """
    Return an iterator yielding dictionaries of leaf exercises that have Radar configurations.
    """
    if not exercises:
        return
    for exercise in exercises:
        # AplusApiDict.get() fetches details for missing keys, even on a leaf.
        child_exercises = exercise.get("exercises") if "exercises" in exercise.keys() else None
        if child_exercises:
            yield from leafs_with_radar_config(child_exercises, course)
        elif has_submittable_files(exercise) is False:
            continue
        else:
            radar_config = get_radar_config(exercise, course)
            if radar_config:
                yield radar_config


def has_submittable_files(exercise):
    """Return whether A+ says an exercise accepts files, or None if unknown."""
    if "has_submittable_files" in exercise.keys():
        return bool(exercise["has_submittable_files"])
    return None


def leaf_exercises(exercises):
    """Yield leaf exercise objects from an A+ course tree."""
    if not exercises:
        return
    for exercise in exercises:
        child_exercises = exercise.get("exercises") if "exercises" in exercise.keys() else None
        if child_exercises:
            yield from leaf_exercises(child_exercises)
        else:
            yield exercise


def submittable_exercises(exercises):
    """
    Return leaf exercises that accept file submissions.
    """
    for exercise in leaf_exercises(exercises):
        accepts_files = has_submittable_files(exercise)
        if accepts_files is True or (
            accepts_files is None
            and "is_submittable" in exercise
            and exercise["is_submittable"]
        ):
            yield exercise


def async_api_read(request, course, has_radar_config):
    """
    Queue an read of all exercises on a given course from the A+ REST API.
    Return an id for the celery.result.AsyncResult that was queued.
    """
    if not DEBUG or CELERY_DEBUG:
        async_task = tasks.get_full_course_config.delay(
            request.user.id, course.id, has_radar_config
        )
        return async_task.id
    async_task = tasks.get_full_course_config(request.user.id, course.id, has_radar_config)
    return async_task


def recompare_all_unmatched(course):
    if not DEBUG or CELERY_DEBUG:
        tasks.recompare_all_unmatched.delay(course.id)
    else:
        tasks.recompare_all_unmatched(course.id)


def _decode_students(students):
    return [u["student_id"] if u["student_id"] else u["username"] for u in students]


def get_student_names(students):
    return [u["full_name"] if u["full_name"] else '' for u in students]


def _detect_submission_id(request):
    if request.method != "POST" or POST_KEY not in request.POST:
        logger.error("Received invalid request to A+ submission hook")
        return None
    try:
        return int(request.POST[POST_KEY])
    except ValueError:
        logger.exception(
            "Received invalid A+ submission id \"%s\" from hook", request.POST[POST_KEY]
        )
        return None
