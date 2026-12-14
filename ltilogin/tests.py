from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from oauthlib.common import Request

from data.models import Course


@override_settings(
    CACHES={
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        "course_report_progress": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        },
    },
)
class CourseLaunchTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("instructor")
        self.client.force_login(self.user)
        self.course_url = "http://aplus.test/api/v2/courses/42/"
        self.launch_data = {
            "lti_version": "LTI-1p0",
            "lti_message_type": "basic-lti-launch-request",
            "user_id": self.user.username,
            "roles": "Instructor",
            "lis_person_contact_email_primary": "instructor@example.test",
            "lis_person_name_given": "Test",
            "lis_person_name_family": "Instructor",
            "custom_user_api_token": "test-token",
            "custom_context_api_id": "42",
            "custom_context_api": self.course_url,
            "context_title": "New A+ course",
            "context_id": "new_course_2026",
        }

    def launch(self, legacy):
        session = self.client.session
        session["legacy_radar"] = legacy
        session.save()
        oauth_request = Request(self.course_url, body=self.launch_data)
        with patch(
            "django_lti_login.views.SignatureOnlyEndpoint.validate_request",
            return_value=(True, oauth_request),
        ), patch(
            "aplus_client.client.AplusTokenClient._load_json_data",
            return_value={
                "id": 42,
                "url": self.course_url,
                "name": "New A+ course",
            },
        ) as load_course:
            response = self.client.post(reverse("lti_login"), self.launch_data)
        return response, load_course

    def test_launch_creates_course_in_both_modes(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                response, load_course = self.launch(legacy)
                self.assertRedirects(response, reverse("index"))
                course = Course.objects.get(api_id=42)
                self.assertEqual(course.key, "new_course_2026")
                self.assertEqual(course.name, "New A+ course")
                self.assertTrue(course.reviewers.filter(pk=self.user.pk).exists())
                self.assertContains(self.client.get(reverse("index")), course.name)
                self.assertEqual(self.client.session["legacy_radar"], legacy)
                load_course.assert_called_once_with(self.course_url)
                course.delete()

    def test_repeated_launch_reuses_existing_course(self):
        self.launch(False)
        response, load_course = self.launch(False)
        self.assertRedirects(response, reverse("index"))
        self.assertEqual(Course.objects.filter(api_id=42).count(), 1)
        load_course.assert_not_called()
