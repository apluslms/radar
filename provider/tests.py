from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, local
from unittest import mock

from aplus_client.client import AplusApiObject, AplusTokenClient
from django.test import SimpleTestCase

from provider import aplus
from provider import tasks
from provider import filesystem
from data import files


class AplusApiUrlTests(SimpleTestCase):
    @mock.patch("data.aplus.files.join_files")
    @mock.patch("data.aplus.tokenizer_config", return_value={})
    @mock.patch("data.aplus.get_api_client")
    def test_binary_submission_file_is_skipped_after_null_limit(
        self, get_client, _tokenizer_config, join_files
    ):
        from data.aplus import get_submission_text
        from django.test import override_settings

        submission = SimpleNamespace(
            key="42",
            exercise=SimpleNamespace(
                course=SimpleNamespace(provider="a+"),
                tokenizer="python",
            ),
        )
        get_client.return_value.load_data.return_value = {
            "files": [
                {"url": "https://plus.test/binary", "filename": "binary.dat"},
                {"url": "https://plus.test/text", "filename": "source.py"},
            ]
        }

        binary_response = mock.Mock()
        binary_chunks = [b"\0" * 64, b"\0" * 1, b"unread"]
        binary_iterator = iter(binary_chunks)
        binary_response.iter_content.side_effect = lambda **_kwargs: binary_iterator
        text_response = mock.Mock()
        text_response.iter_content.return_value = iter([b"print('ok')"])
        get_client.return_value.do_get.side_effect = [binary_response, text_response]
        join_files.return_value = "joined"

        with override_settings(SUBMISSION_NULL_BYTES_LIMIT=64, SUBMISSION_BYTES_LIMIT=10**6):
            result = get_submission_text(
                submission, {"host": "https://plus.test"}
            )

        self.assertEqual(result, "joined")
        join_files.assert_called_once_with({"source.py": "print('ok')"}, {})
        binary_response.close.assert_called_once()
        self.assertEqual(next(binary_iterator), b"unread")

    def test_filesystem_submission_skips_file_after_null_limit(self):
        from django.test import override_settings

        with TemporaryDirectory() as directory:
            Path(directory, "binary.dat").write_bytes(b"\0" * 65)
            Path(directory, "source.py").write_bytes(b"print('ok')")
            with override_settings(SUBMISSION_NULL_BYTES_LIMIT=64):
                files = filesystem._read_directory(directory)

        self.assertEqual(files, {"source.py": "print('ok')"})

    def test_stored_submission_read_stops_after_null_limit(self):
        from django.test import override_settings

        exercise = SimpleNamespace(course=SimpleNamespace(key="course"), key="exercise")
        with TemporaryDirectory() as directory:
            path = Path(directory, "binary")
            path.write_bytes(b"prefix" + b"\0" * 64 + b"\0" + b"unread")
            with (
                override_settings(
                    SUBMISSION_DIRECTORY=directory,
                    SUBMISSION_NULL_BYTES_LIMIT=64,
                ),
                mock.patch("data.files.path_to_exercise", return_value=str(path)),
            ):
                self.assertEqual(files.get_text(exercise, "student.1"), "")

    @mock.patch("provider.tasks.check_if_staff", return_value=False)
    @mock.patch("provider.tasks.aplus.get_radar_config", return_value=None)
    @mock.patch("provider.tasks.prepare_submission")
    @mock.patch("provider.tasks.insert_submission")
    @mock.patch("provider.tasks.submission_exists", return_value=False)
    @mock.patch("provider.tasks.aplus.get_api_client")
    @mock.patch("provider.tasks.Course.objects.get")
    def test_submission_import_can_skip_tokenization(
        self,
        get_course,
        get_client,
        _exists,
        insert,
        prepare,
        _radar_config,
        _staff,
    ):
        from django.test import override_settings

        exercise = mock.Mock(name="exercise")
        course = mock.Mock(key="course", exercises=[])
        course.has_exercise.return_value = True
        course.get_exercise.return_value = exercise
        get_course.return_value = course
        get_client.return_value.load_data.return_value = {
            "id": 1,
            "exercise": {"id": 10},
            "submitters": [{"student_id": "42", "full_name": "Student"}],
            "html_url": "https://plus.test/submissions/1/",
            "submission_time": None,
            "grade": 1,
        }

        with override_settings(TOKENIZE_SUBMISSIONS=False):
            tasks.create_submission.run(1, "course", "https://plus.test/api/1/")

        insert.assert_called_once()
        prepare.assert_not_called()

    @mock.patch("provider.aplus._api_clients", new_callable=local)
    @mock.patch("provider.aplus.AplusTokenClient")
    def test_api_client_is_reused_within_a_thread(self, client_class, _clients):
        first = aplus.get_api_client(None)
        self.assertIs(aplus.get_api_client(None), first)
        client_class.assert_called_once()

    @mock.patch("provider.aplus._api_clients", new_callable=local)
    def test_concurrent_fetches_have_separate_sessions_and_caches(self, _clients):
        both_started = Barrier(2)

        def get_client():
            client = aplus.get_api_client(None)
            both_started.wait(timeout=2)
            self.assertIs(aplus.get_api_client(None), client)
            return client

        with ThreadPoolExecutor(max_workers=2) as executor:
            left = executor.submit(get_client)
            right = executor.submit(get_client)
            clients = [left.result(), right.result()]
        try:
            self.assertIsNot(clients[0], clients[1])
            self.assertIsNot(clients[0].session, clients[1].session)
            self.assertIsNot(clients[0]._cache, clients[1]._cache)
        finally:
            for client in clients:
                client.session.close()

    def test_submittable_tree_does_not_fetch_missing_leaf_children(self):
        client = AplusTokenClient("test")
        tree = AplusApiObject._wrap(client, [{"exercises": [
            {"id": 11, "url": "https://plus.test/api/v2/exercises/11/", "is_submittable": True},
            {"id": 12, "url": "https://plus.test/api/v2/exercises/12/", "is_submittable": False},
        ]}])
        try:
            with mock.patch.object(client, "_load_cached_data", side_effect=AssertionError("Unexpected detail fetch")):
                exercises = list(aplus.submittable_exercises(tree))
            self.assertEqual([exercise["id"] for exercise in exercises], [11])
        finally:
            client.session.close()

    def test_submittable_tree_only_returns_exercises_accepting_files(self):
        client = AplusTokenClient("test")
        tree = AplusApiObject._wrap(client, [{"exercises": [
            {
                "id": 11,
                "url": "https://plus.test/api/v2/exercises/11/",
                "has_submittable_files": True,
            },
            {
                "id": 12,
                "url": "https://plus.test/api/v2/exercises/12/",
                "has_submittable_files": False,
            },
        ]}])
        try:
            exercises = list(aplus.submittable_exercises(tree))
            self.assertEqual([exercise["id"] for exercise in exercises], [11])
        finally:
            client.session.close()

    def test_configured_tree_skips_exercises_without_files(self):
        client = AplusTokenClient("test")
        tree = AplusApiObject._wrap(client, [{
            "id": 11,
            "url": "https://plus.test/api/v2/exercises/11/",
            "has_submittable_files": False,
        }])
        try:
            with mock.patch.object(
                client, "_load_cached_data", side_effect=AssertionError("Unexpected detail fetch")
            ):
                self.assertEqual(list(aplus.leafs_with_radar_config(tree, None)), [])
        finally:
            client.session.close()

    def test_configured_tree_still_loads_required_leaf_configuration(self):
        client = AplusTokenClient("test")
        url = "https://plus.test/api/v2/exercises/11/"
        tree = AplusApiObject._wrap(client, [{"id": 11, "url": url}])
        details = {
            "id": 11, "url": url, "display_name": "Exercise",
            "exercise_info": {"radar": {"tokenizer": "skip"}},
        }
        try:
            with mock.patch.object(client, "_load_cached_data", return_value=details) as fetch:
                configs = list(aplus.leafs_with_radar_config(tree, None))
            fetch.assert_called_once_with(url)
            self.assertEqual(configs[0]["exercise_key"], "11")
        finally:
            client.session.close()

    def test_metadata_refresh_fetches_course_and_roster_concurrently(self):
        both_started = Barrier(2)
        course_data = mock.Mock()
        course_data.get.return_value = []

        def course_response(*args, **kwargs):
            both_started.wait(timeout=2)
            return course_data

        def roster_response(*args, **kwargs):
            both_started.wait(timeout=2)
            return []

        course_client = mock.Mock()
        course_client.load_data.side_effect = course_response
        roster_client = mock.Mock()
        roster_client.load_data.side_effect = roster_response
        course = SimpleNamespace(
            provider="a+",
            pk=42,
            url="https://plus.example.com/api/v2/courses/42/",
            api_id=42,
            get_student=mock.Mock(),
            students=SimpleNamespace(filter=mock.Mock(return_value=[])),
        )

        with (
            mock.patch("provider.aplus.AplusTokenClient", side_effect=[course_client, roster_client]),
            mock.patch("provider.aplus.build_api_url", side_effect=lambda _course, path: path),
        ):
            aplus.import_missing_course_metadata(course, refresh=True)

        course_client.load_data.assert_called_once_with(course.url, skip_cache=True)
        roster_client.load_data.assert_called_once_with("/api/v2/courses/42/students/", skip_cache=True)

    @mock.patch("provider.aplus.config_loaders.provider_config")
    def test_build_api_url_uses_provider_host_for_relative_paths(self, provider_config):
        provider_config.return_value = {"host": "https://plus.example.com"}
        course = SimpleNamespace(provider="demo")

        self.assertEqual(
            aplus.build_api_url(course, "/api/v2/submissions/123/"),
            "https://plus.example.com/api/v2/submissions/123/",
        )

    @mock.patch("provider.aplus.get_api_client")
    @mock.patch("provider.aplus.build_api_url", return_value="https://plus.example.com/api/v2/courses/42/students/")
    def test_sync_student_names_uses_paginated_course_roster(self, build_api_url, get_api_client):
        unnamed = mock.Mock(key="123456", name="No Name")
        named = mock.Mock(key="654321", name="Existing Name")
        students = mock.Mock()
        students.all.return_value = [unnamed, named]
        course = SimpleNamespace(api_id=42, students=students)
        roster = mock.MagicMock()
        roster.__iter__.return_value = iter([
            {"student_id": "123456", "full_name": "Matti Meikäläinen"},
            {"student_id": "654321", "full_name": "Updated Name"},
        ])
        get_api_client.return_value.load_data.return_value = roster

        with mock.patch("provider.aplus.Student.objects") as student_objects:
            updated = aplus.sync_student_names(course)

        self.assertEqual(updated, 2)
        self.assertEqual(unnamed.name, "Matti Meikäläinen")
        self.assertEqual(named.name, "Updated Name")
        student_objects.bulk_update.assert_called_once_with([unnamed, named], ["name"])
        build_api_url.assert_called_once()
        get_api_client.return_value.load_data.assert_called_once()

    @mock.patch("provider.aplus.get_api_client")
    @mock.patch("provider.aplus.build_api_url", return_value="https://plus.example.com/api/v2/courses/42/students/")
    def test_sync_student_names_clears_placeholder_full_name_from_api(self, build_api_url, get_api_client):
        unnamed = mock.Mock(key="123456", name="No Name")
        students = mock.Mock()
        students.all.return_value = [unnamed]
        course = SimpleNamespace(api_id=42, students=students)
        get_api_client.return_value.load_data.return_value = [
            {"student_id": "123456", "full_name": "   no name   "},
        ]

        with mock.patch("provider.aplus.Student.objects") as student_objects:
            updated = aplus.sync_student_names(course)

        self.assertEqual(updated, 1)
        self.assertEqual(unnamed.name, "")
        student_objects.bulk_update.assert_called_once_with([unnamed], ["name"])
        build_api_url.assert_called_once()


class CourseDolosReportTests(SimpleTestCase):
    @mock.patch("provider.tasks.celery.current_app.control.inspect")
    @mock.patch("provider.tasks.Course.objects.get")
    def test_inspection_task_only_returns_current_course_tasks(
        self, get_course, inspect
    ):
        course = SimpleNamespace(pk=42, key="course42")
        get_course.return_value = course
        inspector = inspect.return_value
        inspector.active.return_value = {
            "worker@host": [
                {
                    "id": "task-1",
                    "name": "provider.tasks.generate_course_dolos_task",
                    "args": ["course42"],
                    "kwargs": {},
                },
                {
                    "id": "other-task",
                    "name": "provider.tasks.generate_course_dolos_task",
                    "args": ["other-course"],
                    "kwargs": {},
                },
            ],
        }
        inspector.reserved.return_value = {
            "worker@host": [
                {
                    "id": "task-2",
                    "name": "provider.tasks.generate_course_dolos_task",
                    "args": ["course42"],
                    "kwargs": {},
                },
            ],
        }
        inspector.scheduled.return_value = {}
        cache = mock.MagicMock()

        with mock.patch("provider.tasks.caches", {
            "default": cache,
            "course_report_progress": cache,
        }):
            tasks.inspect_course_tasks.run(course.pk, "snapshot", "lock")

        snapshot = cache.set.call_args.args[1]
        self.assertEqual([task["id"] for task in snapshot["tasks"]], ["task-1", "task-2"])
        self.assertTrue(all(task["duplicate_count"] == 2 for task in snapshot["tasks"]))

    @mock.patch("provider.tasks.create_submission")
    @mock.patch("provider.tasks.aplus.get_api_client")
    @mock.patch("provider.tasks.Exercise.objects.get")
    def test_submission_reload_preserves_exercise_progress_fields(
        self, get_exercise, get_client, _create_submission
    ):
        exercise = mock.Mock()
        exercise.key = "ex1"
        exercise.course = mock.Mock()
        exercise.matching_start_time = ""
        exercise.submissions.all.return_value.delete.return_value = None
        get_exercise.return_value = exercise
        get_client.return_value.load_data.return_value = [
            {"id": 1, "url": "https://plus.test/submissions/1/"}
        ]
        cache = mock.MagicMock()
        cache.get.return_value = {
            "phase": "refreshing",
            "current_exercise": "Exercise 1",
            "exercises_done": 2,
            "exercises_total": 56,
            "updated_at": 1,
        }

        with mock.patch("provider.tasks.caches", {
            "course_report_progress": cache,
        }):
            tasks.reload_exercise_submissions.run(1, "https://plus.test/exercises/1/submissions/", "key")

        payload = cache.set.call_args.args[1]
        self.assertEqual(payload["current_exercise"], "Exercise 1")
        self.assertEqual(payload["exercises_total"], 56)
        self.assertEqual(payload["submissions_done"], 1)
        self.assertEqual(payload["submissions_total"], 1)

    @mock.patch("provider.tasks._reload_exercise_submissions_sync")
    @mock.patch("provider.tasks._report_course_progress")
    @mock.patch("provider.tasks._should_include_all_submissions", return_value=False)
    @mock.patch("provider.tasks._build_exercise_dolos_report")
    @mock.patch("provider.tasks.Course.objects.get")
    def test_course_report_refreshes_all_exercises_before_generating(
        self, get_course, build_report, _include_all, _report_progress, refresh_exercise,
    ):
        exercises = [
            SimpleNamespace(id=11, key="ex1", name="Exercise 1"),
            SimpleNamespace(id=12, key="ex2", name="Exercise 2"),
        ]
        exercise_query = mock.MagicMock()
        exercise_query.select_related.return_value.all.return_value = exercises
        get_course.return_value = SimpleNamespace(
            pk=42, name="Course", provider="a+", exercises=exercise_query
        )
        events = []
        refresh_exercise.side_effect = lambda exercise, *_args: events.append(("refresh", exercise.key))
        build_report.side_effect = lambda exercise, **_kwargs: (
            events.append(("report", exercise.key))
            or {"report_id": "REPORT", "submissions_included": 2}
        )

        with mock.patch("provider.tasks.ExerciseDolosReport.objects"):
            tasks.generate_course_dolos_task.run(
                "course", force=True, refresh_submissions=True
            )

        self.assertEqual(
            [item.args[0] for item in refresh_exercise.call_args_list],
            exercises,
        )
        self.assertEqual(
            events,
            [("refresh", "ex1"), ("refresh", "ex2"), ("report", "ex1"), ("report", "ex2")],
        )
        self.assertEqual(refresh_exercise.call_count, 2)
        self.assertEqual(build_report.call_count, 2)

    @mock.patch("provider.tasks._report_course_progress")
    @mock.patch("provider.tasks._should_include_all_submissions", side_effect=AssertionError("Scope must be explicit"))
    @mock.patch("provider.tasks._build_exercise_dolos_report")
    @mock.patch("provider.tasks.Course.objects.get")
    def test_forced_regeneration_replaces_the_requested_scope_for_every_exercise(
        self, get_course, build_report, automatic_scope, _report_progress,
    ):
        exercises = [
            SimpleNamespace(id=11, key="ex1", name="Exercise 1"),
            SimpleNamespace(id=12, key="ex2", name="Exercise 2"),
        ]
        get_course.return_value.exercises.select_related.return_value.all.return_value = exercises
        get_course.return_value.pk = 42
        build_report.return_value = {"report_id": "NEW_REPORT", "submissions_included": 2}
        for include_all in (False, True):
            with self.subTest(include_all=include_all):
                build_report.reset_mock()
                with mock.patch("provider.tasks.ExerciseDolosReport.objects") as reports:
                    result = tasks.generate_course_dolos_task.run("course", force=True, include_all=include_all)
                self.assertEqual(result["exercises_failed"], [])
                self.assertEqual(build_report.call_count, 2)
                self.assertEqual([call.kwargs["include_all"] for call in build_report.call_args_list],
                                 [include_all, include_all])
                self.assertEqual([call.kwargs["include_all"] for call in reports.update_or_create.call_args_list],
                                 [include_all, include_all])
                reports.filter.assert_not_called()
        automatic_scope.assert_not_called()

    @mock.patch("provider.tasks._report_course_progress")
    @mock.patch("provider.tasks._should_include_all_submissions", side_effect=[False, True])
    @mock.patch("provider.tasks._build_exercise_dolos_report")
    @mock.patch("provider.tasks.Course.objects.get")
    def test_course_report_generates_and_stores_every_exercise(
        self, get_course, build_report, _include_all, _report_progress
    ):
        exercises = [
            SimpleNamespace(id=11, key="ex1", name="Exercise 1"),
            SimpleNamespace(id=12, key="ex2", name="Exercise 2"),
        ]
        exercise_query = mock.MagicMock()
        exercise_query.select_related.return_value.all.return_value = exercises
        get_course.return_value = SimpleNamespace(pk=42, name="Course", exercises=exercise_query)
        build_report.side_effect = [
            {"report_id": "REPORT_1", "submissions_included": 2},
            {"report_id": "REPORT_2", "submissions_included": 3},
        ]

        with mock.patch("provider.tasks.ExerciseDolosReport.objects") as report_objects:
            report_objects.filter.return_value.first.return_value = None
            result = tasks.generate_course_dolos_task.run("course")

        self.assertEqual(result["report_ids"], ["REPORT_1", "REPORT_2"])
        self.assertEqual(result["exercises_processed"], result["exercises_total"])
        self.assertEqual(result["exercises_failed"], [])
        self.assertEqual(build_report.call_count, len(exercises))
        self.assertEqual(
            [call.kwargs["include_all"] for call in build_report.call_args_list],
            [False, True],
        )
        self.assertEqual(result["reports_generated"], 2)
        self.assertEqual(result["reports_reused"], 0)
        report_objects.update_or_create.assert_has_calls([
            mock.call(
                exercise=exercises[0],
                include_all=False,
                defaults={"report_id": "REPORT_1", "submissions_included": 2},
            ),
            mock.call(
                exercise=exercises[1],
                include_all=True,
                defaults={"report_id": "REPORT_2", "submissions_included": 3},
            ),
        ])

    @mock.patch("provider.tasks._report_course_progress")
    @mock.patch("provider.tasks._should_include_all_submissions", side_effect=[False, True])
    @mock.patch("provider.tasks._build_exercise_dolos_report")
    @mock.patch("provider.tasks.Course.objects.get")
    def test_course_report_reuses_every_stored_exercise_report(
        self, get_course, build_report, _include_all, _report_progress
    ):
        exercises = [
            SimpleNamespace(id=11, key="ex1", name="Exercise 1"),
            SimpleNamespace(id=12, key="ex2", name="Exercise 2"),
        ]
        exercise_query = mock.MagicMock()
        exercise_query.select_related.return_value.all.return_value = exercises
        get_course.return_value = SimpleNamespace(pk=42, name="Course", exercises=exercise_query)
        stored_reports = [
            SimpleNamespace(report_id="REPORT_1", submissions_included=2),
            SimpleNamespace(report_id="REPORT_2", submissions_included=3),
        ]

        with mock.patch("provider.tasks.ExerciseDolosReport.objects") as report_objects:
            report_objects.filter.return_value.first.side_effect = stored_reports
            result = tasks.generate_course_dolos_task.run("course")

        self.assertEqual(result["report_ids"], ["REPORT_1", "REPORT_2"])
        self.assertEqual(result["reports_reused"], 2)
        self.assertEqual(result["reports_generated"], 0)
        build_report.assert_not_called()
        report_objects.update_or_create.assert_not_called()

    @mock.patch("provider.tasks._report_course_progress")
    @mock.patch("provider.tasks._should_include_all_submissions", return_value=False)
    @mock.patch("provider.tasks._build_exercise_dolos_report")
    @mock.patch("provider.tasks.Course.objects.get")
    def test_forced_course_report_replaces_stored_exercise_report(
        self, get_course, build_report, _include_all, _report_progress
    ):
        exercise = SimpleNamespace(id=11, key="ex1", name="Exercise 1")
        exercise_query = mock.MagicMock()
        exercise_query.select_related.return_value.all.return_value = [exercise]
        get_course.return_value = SimpleNamespace(pk=42, name="Course", exercises=exercise_query)
        build_report.return_value = {
            "report_id": "NEW_REPORT",
            "submissions_included": 2,
        }

        with mock.patch("provider.tasks.ExerciseDolosReport.objects") as report_objects:
            with mock.patch("provider.tasks.caches") as caches:
                result = tasks.generate_course_dolos_task.run("course", force=True)
        version_call = next(
            item for item in caches["default"].set.call_args_list if item.args[0] == "course_home_version:42"
        )
        self.assertEqual(version_call.args[0], "course_home_version:42")
        self.assertIsNone(version_call.args[2])

        report_objects.filter.assert_not_called()
        build_report.assert_called_once()
        report_objects.update_or_create.assert_called_once_with(
            exercise=exercise,
            include_all=False,
            defaults={"report_id": "NEW_REPORT", "submissions_included": 2},
        )
        self.assertEqual(result["reports_generated"], 1)
