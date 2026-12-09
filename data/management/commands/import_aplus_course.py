import requests
from aplus_client.client import AplusTokenClient
from aplus_client.django.models import ApiNamespace
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from data.models import Course, URLKeyField
from provider.aplus import build_api_url


class Command(BaseCommand):
    help = "Create or update Radar courses from the configured A+ API, without an LTI login."

    def add_arguments(self, parser):
        parser.add_argument("course_ids", nargs="+", type=int, help="A+ course instance API ids")

    def handle(self, *args, **options):
        host = settings.PROVIDERS["a+"]["host"]
        client = AplusTokenClient(settings.APLUS_ROBOT_TOKEN)
        namespace = ApiNamespace.get_by_url(host)
        for course_id in options["course_ids"]:
            url = build_api_url(None, "/api/v2/courses/%d/" % course_id, config={"host": host})
            try:
                data = client.load_data(url)
            except requests.RequestException as err:
                raise CommandError("Could not load %s: %s" % (url, err))
            if data is None:
                raise CommandError("A+ returned no data for %s; check the URL and token." % url)
            course = Course.objects.get_new_or_updated(
                data,
                namespace=namespace,
                key=URLKeyField.safe_version("%s/%d" % (namespace.domain, course_id)),
            )
            self.stdout.write("Imported course %s: %s" % (course.key, course.name))
