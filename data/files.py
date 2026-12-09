"""
Storing submission source in file system.

"""

import fcntl
import os
import codecs

from django.conf import settings
import logging


logger = logging.getLogger("radar.data")


def acquire_lock():
    f = open(os.path.join(settings.SUBMISSION_DIRECTORY, "manage.lock"), "w")
    try:
        fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return f


def get_text(exercise, name):
    # Remove _STAFF suffix, so the file can be found with its original name.
    name = name.replace("_STAFF", "")
    path = path_to_exercise(exercise, name)
    if os.path.exists(path):
        chunks = []
        null_bytes = 0
        with open(path, "rb") as f:
            while chunk := f.read(512):
                null_bytes += chunk.count(b"\0")
                if null_bytes > settings.SUBMISSION_NULL_BYTES_LIMIT:
                    logger.warning(
                        "Skipped %s: file exceeded the %d null-byte limit",
                        path,
                        settings.SUBMISSION_NULL_BYTES_LIMIT,
                    )
                    return ""
                chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", "replace")
    return ""


def put_text(exercise, name, text):
    path = path_to_exercise(exercise, name)
    dirpath = os.path.dirname(path)
    if not os.path.exists(dirpath):
        os.makedirs(dirpath)
    with codecs.open(path, "w", "utf-8") as f:
        f.write(text)


def get_submission_text(submission, config=None):
    return get_text(
        submission.exercise, "%s.%d" % (submission.student.key, submission.pk)
    )


def put_submission_text(submission, text):
    return put_text(
        submission.exercise, "%s.%d" % (submission.student.key, submission.pk), text
    )


def path_to_exercise(exercise, name):
    return os.path.join(
        settings.SUBMISSION_DIRECTORY, exercise.course.key, exercise.key, name
    )


def join_files(file_map, config):
    content = []
    for file_name in sorted(file_map.keys()):
        content.append(config["separator"] % (file_name))
        content.append(file_map[file_name])
    return os.linesep.join(content)
