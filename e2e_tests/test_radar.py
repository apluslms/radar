# Imports
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import pytest
from django.template.loader import render_to_string
from django.test import RequestFactory
from data.models import Student
from review.views import _build_group_rows
from playwright.sync_api import Page, expect
from random import randrange
from e2e_tests.helpers import login, save_and_navigate_back, change_value


@pytest.mark.parametrize("status", ["pending", "failed", "ready"])
def test_overview_renders_loading_failure_and_ready_states(page: Page, status: str) -> None:
    root = Path(__file__).resolve().parents[1]
    request = RequestFactory().get("/demo/students/")
    request.session = {"legacy_radar": False}
    request.user = SimpleNamespace(is_authenticated=True)
    course = SimpleNamespace(pk=1, key="demo", name="Large demo course")
    students = [
        Student(pk=index + 1, course_id=1, key="student%s" % index, name="Student %s" % index)
        for index in range(50)
    ]
    pairs = [
        {"a_key": left, "b_key": right, "a_name": left, "b_name": right,
         "exercise_count": 5, "avg_similarity": .91, "max_similarity": .98}
        for left, right in (("student0", "student1"), ("student0", "student2"), ("student1", "student2"))
    ]
    summary = {
        "pair_rows": pairs,
        "group_rows": _build_group_rows(pairs, {student.key: student.display_name for student in students}),
        "stats": {"pairs_total": 3, "groups_total": 1, "min_exercises": 5, "min_similarity_percent": 83},
        "missing_reports": [{"exercise_name": "Multiple-choice exercise", "report_id": "MISSING"}],
    }
    state = {"status": status, "message": "The worker could not load this section." if status == "failed" else ""}
    html = render_to_string("review/students_hub.html", {
        "course": course, "students": students, "flagged_comparisons": [],
        "students_page": {"number": 1, "next_url": "?students_page=2"},
        "flagged_page": {"number": 1}, "flags_background_state": state, "background_state": state,
        "course_report_id": "REPORT", "course_report_summary": summary if status == "ready" else None,
        "course_report_summary_error": state["message"], "exercise_count": 10,
        "min_similarity_percent": 83, "min_exercises": 5,
        "show_submission_switch": True, "cache_only_status": True,
    }, request=request)

    def respond(route):
        path = urlsplit(route.request.url).path
        assets = {
            "/static/pico.min.css": ("text/css", root / "static/pico.min.css"),
            "/static/course_report.js": ("application/javascript", root / "static/course_report.js"),
            "/static/refresh_progress.js": ("application/javascript", root / "static/refresh_progress.js"),
        }
        if path in assets:
            content_type, source = assets[path]
            route.fulfill(content_type=content_type, body=source.read_text())
        elif route.request.is_navigation_request():
            route.fulfill(content_type="text/html", body=html)
        else:
            route.fulfill(json={"status": "failed", "message": "The worker could not load this section."})

    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("http://radar.test/**", respond)
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto("http://radar.test/demo/students/")
    expect(page.get_by_role("heading", name="Similarity Summary")).to_be_visible()
    expect(page.locator(".hub-sidebar > a")).to_have_count(50)
    expect(page.get_by_role("navigation", name="Student pages").get_by_text("Next")).to_be_visible()
    if status == "ready":
        tooltip = page.get_by_role("tooltip", include_hidden=True)
        warning = page.get_by_role("img", name="Missing or failed exercise reports")
        expect(tooltip).to_be_hidden()
        warning.hover()
        expect(tooltip).to_be_visible()
        expect(tooltip).to_contain_text("Missing/failed report for following exercises:")
        expect(tooltip).to_contain_text("Multiple-choice exercise")
        expect(tooltip).not_to_contain_text("MISSING")
        page.get_by_role("heading", name="Similarity Summary").hover()
        expect(tooltip).to_be_hidden()
        warning.focus()
        expect(tooltip).to_be_visible()
        expect(page.get_by_text("No flagged pairs or submissions on this page.")).to_be_visible()
        expect(page.locator(".group-members a")).to_have_count(3)
        expect(page.locator(".group-members")).to_contain_text("Student 0")
        expect(page.locator("[data-background-loading]")).to_have_count(0)
    else:
        expect(page.locator("[data-background-loading]")).to_have_count(2)
        expect(page.get_by_role("button", name="Retry")).to_have_count(2)
        expect(page.get_by_text("No flagged pairs or submissions on this page.")).to_have_count(0)
    assert not errors


@pytest.mark.parametrize("template", ["student_hub", "student_pair_hub"])
def test_student_detail_pages_render_bounded_results_and_preserve_paging_scope(page: Page, template: str) -> None:
    request = RequestFactory().get("/demo/students/?all=1")
    request.session = {"legacy_radar": False}
    request.user = SimpleNamespace(is_authenticated=True)
    course = SimpleNamespace(pk=1, key="demo", name="Demo")
    student_a = Student(pk=1, course_id=1, key="studentA", name="Alice")
    student_b = Student(pk=2, course_id=1, key="studentB", name="Bob")
    exercise = SimpleNamespace(key="ex1", name="Exercise 1")
    matches = [
        {"student_key": "other%s" % index, "student_name": "Other %s" % index, "similarity": .9}
        for index in range(50)
    ]
    comparisons = [{
        "left_submission_id": str(index + 1), "right_submission_id": str(index + 101),
        "similarity": .9, "flagged": False,
    } for index in range(50)]
    next_page = {"number": 1, "next_url": "?all=1&comparisons_page=2"}
    context = {
        "course": course, "student": student_a, "student_a": student_a, "student_b": student_b,
        "students": [student_a, student_b], "include_all": True, "cache_only_status": True,
        "background_state": {"status": "ready"}, "latest_report_ids": ["REPORT"],
        "rows": [{
            "exercise": exercise, "generated": True, "match": ("other0", .9),
            "all_matches": matches, "match_count": 120, "report_url": "/exercise/",
        }],
        "pair_rows": [{"exercise": exercise, "similarity": .9, "comparison_rows": comparisons}],
        "exercises_page": {"number": 1, "next_url": "?all=1&exercises_page=2"},
        "students_page": {"number": 1, "next_url": "?all=1&students_page=2"},
        "comparisons_page": next_page,
    }
    html = render_to_string("review/%s.html" % template, context, request=request)

    def respond(route):
        if route.request.is_navigation_request():
            route.fulfill(content_type="text/html", body=html)
        else:
            route.fulfill(json={"status": "idle"})

    page.route("http://radar.test/**", respond)
    page.goto("http://radar.test/demo/students/?all=1")
    if template == "student_hub":
        expect(page.get_by_text("Strongest 50 of 120 matches")).to_be_visible()
        page.get_by_text("Strongest 50 of 120 matches").click()
        expect(page.get_by_text("Open the exercise report to inspect all matches.")).to_be_visible()
        pager = page.get_by_role("navigation", name="Exercise pages")
    else:
        expect(page.get_by_text("Up to 50 submission comparisons per page", exact=False)).to_be_visible()
        expect(page.get_by_role("link", name="Open Dolos report", exact=False)).to_have_count(50)
        pager = page.get_by_role("navigation", name="Comparison pages")
    pager.get_by_role("link", name="Next").click()
    assert "all=1" in page.url
    assert ("exercises_page=2" if template == "student_hub" else "comparisons_page=2") in page.url
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_course_status_polling_does_not_overlap_requests(page: Page) -> None:
    source = (Path(__file__).resolve().parents[1] / "static/course_report.js").read_text()
    counts = page.evaluate("""async (source) => {
        let tick, finish, reject;
        let requests = 0;
        const script = {getAttribute: name => ({
            'data-generate-url': '/generate',
            'data-check-url-template': '/check/__TASK__',
            'data-check-current-url': '/current'
        })[name]};
        const document = {currentScript: script, getElementById: () => null};
        const window = {
            setInterval: fn => {tick = fn; return 1;},
            clearInterval: () => {}
        };
        const fetch = url => {
            requests += 1;
            if (url === '/current') {
                return Promise.resolve({json: () => Promise.resolve({status: 'pending', task_id: 'task'})});
            }
            return new Promise((resolve, fail) => {finish = resolve; reject = fail;});
        };
        new Function('document', 'window', 'fetch', source)(document, window, fetch);
        const flush = () => new Promise(resolve => setTimeout(resolve, 0));
        await flush();
        tick(); tick(); tick();
        const counts = [requests];
        finish({json: () => Promise.resolve({status: 'pending'})});
        await flush();
        tick();
        counts.push(requests);
        reject(new Error('Transient failure'));
        await flush();
        tick();
        counts.push(requests);
        finish({json: () => Promise.resolve({status: 'ready'})});
        await flush();
        return counts;
    }""", source)
    assert counts == [2, 3, 4]


def test_course_report_partial_regeneration_displays_failed_exercise(page: Page) -> None:
    source = (Path(__file__).resolve().parents[1] / "static/course_report.js").read_text()
    page.route("http://radar.test/**", lambda route: route.fulfill(json={
        "status": "ready", "report_ids": ["NEW_REPORT"],
        "exercises_failed": [{"key": "ex2", "name": "Exercise 2", "error": "Source fetch failed"}],
    }))
    page.goto("http://radar.test/")
    page.set_content("""
        <button id="generateCourseBtn"></button>
        <div id="hubCourseProgress"><p id="hubCourseProgressText"></p></div>
    """)
    page.evaluate("""source => {
        const script = document.createElement('script');
        script.setAttribute('data-generate-url', '/generate?all=1');
        script.setAttribute('data-check-url-template', '/check/__TASK__');
        script.setAttribute('data-check-current-url', '/current');
        script.textContent = source;
        document.body.appendChild(script);
    }""", source)
    expect(page.locator("#hubCourseProgressText")).to_contain_text("Exercise 2: Source fetch failed")
    expect(page.locator("#hubCourseProgressText")).to_contain_text("Some exercise reports were not replaced")
    expect(page.locator("#generateCourseBtn")).to_be_enabled()


def test_overview_background_panels_poll_and_retry_independently(page: Page) -> None:
    partial = "review/_background_loading.html"
    state = {"status": "pending"}
    html = render_to_string(partial, {"background_state": state})
    html += render_to_string(partial, {"background_state": state, "background_section": "flags"})
    requests = {"summary": 0, "flags": 0}

    def respond(route):
        parameters = parse_qs(urlsplit(route.request.url).query)
        if "background" not in parameters:
            route.fulfill(content_type="text/html", body=html)
            return
        section = parameters.get("section", ["summary"])[0]
        requests[section] += 1
        route.fulfill(json={"status": "failed", "message": "%s failure %s" % (section, requests[section])})

    page.route("http://radar.test/**", respond)
    page.goto("http://radar.test/students")
    panels = page.locator("[data-background-loading]")
    expect(panels.nth(0)).to_contain_text("summary failure 1")
    expect(panels.nth(1)).to_contain_text("flags failure 1")
    panels.nth(1).get_by_role("button", name="Retry").click()
    expect(panels.nth(1)).to_contain_text("flags failure 2")
    expect(panels.nth(0)).to_contain_text("summary failure 1")
    assert requests == {"summary": 1, "flags": 2}


def test_background_loading_shows_measured_percentage_and_indeterminate_calculation_stage(page: Page) -> None:
    html = render_to_string("review/_background_loading.html", {"background_state": {"status": "pending"}})
    polls = 0

    def respond(route):
        nonlocal polls
        if "background=1" not in route.request.url:
            route.fulfill(content_type="text/html", body=html)
            return
        polls += 1
        payload = (
            {"status": "pending", "message": "Loading exercise reports", "completed": 2, "total": 4}
            if polls == 1 else {"status": "pending", "message": "Finding matching student groups..."}
        )
        route.fulfill(json=payload)

    page.route("http://radar.test/**", respond)
    page.goto("http://radar.test/students")
    expect(page.locator("[data-background-message]")).to_have_text("Loading exercise reports: 2/4 (50%)")
    progress = page.get_by_role("progressbar")
    expect(progress).to_have_attribute("value", "2")
    expect(progress).to_have_attribute("max", "4")
    expect(page.locator("[data-background-elapsed]")).to_contain_text("s elapsed")
    expect(page.locator("[data-background-message]")).to_have_text("Finding matching student groups...")
    assert progress.get_attribute("value") is None
    assert progress.get_attribute("max") is None


# Test login
def test_login(page: Page) -> None:
    login(page)
    expect(page.get_by_role('button', name='Logout')).to_be_visible()


# Test logout
def test_logout(page: Page) -> None:
    login(page)
    page.get_by_role('button', name='Logout').click()
    expect(page.get_by_text('Username')).to_be_visible()
    expect(page.get_by_text('Password')).to_be_visible()


# Test change exercise name
def test_change_exercise_name(page: Page) -> None:
    exercise_num = randrange(9) + 1
    login(page)
    current_exercise_name = page.locator('td > a').first.inner_text()
    change_value(page, 'Name', f'exercise{exercise_num}')
    change_value(page, 'Name', f'{current_exercise_name}')


# Test change exercise tokenizer
def test_change_tokenizer(page: Page) -> None:
    tokenizers = [
        ("skip", "Skip"),
        ("scala", "Scala"),
        ("python", "Python"),
        ("js", "JavaScript (ECMA 2016)"),
        ("html", "HTML5"),
        ("css", "CSS"),
    ]

    login(page)
    page.get_by_role('link', name=' Settings').first.click()

    current_tokenizer = page.locator('#id_tokenizer').input_value()
    current_tokenizer_index = [x for x, y in enumerate(tokenizers) if y[0] == current_tokenizer][0]
    new_tokenizer_index = randrange(len(tokenizers))
    while current_tokenizer_index == new_tokenizer_index:
        new_tokenizer_index = randrange(len(tokenizers))

    page.get_by_label('Tokenizer type').select_option(index=new_tokenizer_index)
    save_and_navigate_back(page)
    expect(page.locator('tbody')).to_contain_text(tokenizers[new_tokenizer_index][1])
    page.get_by_role('link', name=' Settings').first.click()
    page.get_by_label('Tokenizer type').select_option(index=current_tokenizer_index)
    save_and_navigate_back(page)
    expect(page.locator('tbody')).to_contain_text(tokenizers[current_tokenizer_index][1])


# Test change exercise minimum match tokens
def test_change_minimum_match_tokens(page: Page) -> None:
    min_tokens = randrange(8) + 3
    login(page)
    current_min_tokens = int(page.locator('tr > td:nth-child(9)').first.inner_text().split(' ')[0])
    change_value(page, 'Minimum match tokens', f'{min_tokens}')
    change_value(page, 'Minimum match tokens', f'{current_min_tokens}', ' tokens')


# Test visibility of histogram and grid
def test_similarity_visibility(page: Page) -> None:
    login(page)
    page.locator('td > a').first.click()
    expect(page.get_by_role('img')).to_contain_text('0.00.10.20.30.40.50.60.70.80.91.0')
    expect(page.locator('.comparison-grid')).to_be_visible()


# Test visibility of exercise histogram
def test_histogram_visibility(page: Page) -> None:
    login(page)
    page.get_by_role('link', name=' Exercise histograms').click()
    expect(page.get_by_role('img').first).to_contain_text('0.00.10.20.30.40.50.60.70.80.91.0')


# Test visibility of graph view
def test_graph_view(page: Page) -> None:
    login(page)
    page.get_by_role('link', name=' Graph view').click()
    page.get_by_role('button', name='Build graph').click()
    expect(page.locator('#datetime')).to_contain_text('Date & Time graph created:')


# Test visibility of cluster view
def test_cluster_view(page: Page) -> None:
    login(page)
    page.get_by_role('link', name=' Clusters view').click()
    page.get_by_role("button", name="Build table").click()
    page.get_by_role("link", name="Cluster 1").click()
    expect(page.get_by_role("heading", name="Hide Students")).to_be_visible()


# Test visibility of student view
def test_student_view(page: Page) -> None:
    login(page)
    page.get_by_role('link', name=' Students view').click()
    page.locator('.dt-left > a').first.click()
    expect(page.locator('.content.container-fluid > p').first).to_contain_text(
        re.compile(r'All comparisons for .+ with similarity greater than .+%')
    )


# Test visibility of flagged pairs
def test_flagged_pairs(page: Page) -> None:
    login(page)
    page.locator('td > a').first.click()
    page.get_by_role('link', name=re.compile(r'.+% .+ → .+')).first.click()
    page.locator('[name="review"]').click()
    page.get_by_role('link', name='Plagiate', exact=True).click()
    page.locator('.breadcrumb > li:nth-child(2)').click()
    page.get_by_role('link', name=' Flagged pairs').click()
    page.get_by_role('link', name=re.compile(r'.+ → .+')).click()
    page.get_by_role('link', name='Get summary of marked').click()
    expect(page.get_by_role('heading')).to_contain_text('Similarity Summary')
    page.locator('.breadcrumb > li:nth-child(2)').click()
    page.locator('td > a').first.click()
    page.get_by_role('link', name=re.compile(r'.+% .+ → .+')).first.click()
    page.locator('[name="review"]').click()
    page.get_by_role('link', name='Unspecified match', exact=True).click()
