from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.template import Context, Template
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import URLPattern, URLResolver, get_resolver, resolve, reverse

from mysite.navigation import NON_PAGES, PAGES, navigation_for


def first_party_routes(resolver, namespace=""):
    for pattern in resolver.url_patterns:
        if isinstance(pattern, URLResolver):
            module = getattr(pattern.urlconf_name, "__name__", pattern.urlconf_name)
            if pattern.namespace == "admin" or module == "django.contrib.auth.urls":
                continue
            prefix = namespace + (pattern.namespace + ":" if pattern.namespace else "")
            yield from first_party_routes(pattern, prefix)
        elif isinstance(pattern, URLPattern):
            yield namespace + (pattern.name or "<unnamed:" + str(pattern.pattern) + ">")


class StructuralNavigationTests(SimpleTestCase):
    def nav(self, url, context=None, admin=True, session=None):
        request = RequestFactory().get(url, HTTP_REFERER="https://test.example/unrelated/")
        request.resolver_match = resolve(request.path)
        request.user = SimpleNamespace(is_superuser=admin, is_authenticated=True)
        request.session = session or {}
        return navigation_for(request, context or {})

    def test_every_first_party_route_is_classified(self):
        actual = set(first_party_routes(get_resolver()))
        self.assertFalse(PAGES.keys() & NON_PAGES)
        self.assertEqual(actual, PAGES.keys() | NON_PAGES)
        for route, (_, parent) in PAGES.items():
            seen = {route}
            while parent is not None:
                self.assertIn(parent, PAGES)
                self.assertNotIn(parent, seen)
                seen.add(parent)
                parent = PAGES[parent][1]

    def test_settings_tabs_are_siblings_and_not_browser_history(self):
        for url in ("/tender-selection/settings/", "/tender-selection/settings/?tab=monitor"):
            nav = self.nav(url, session={"ts_last_view": "kanban"})
            self.assertEqual(nav["parent"]["url"], "/tender-selection/?view=list")
            self.assertEqual(nav["parent"]["label"], "Входящие")
            self.assertEqual(nav["parent"]["scope"], "tenders:incoming")
        self.assertEqual(self.nav("/tender-selection/evaluation-settings/")["parent"]["url"],
                         "/tender-selection/?view=kanban")
        self.assertEqual(self.nav("/tender-selection/word-audit/")["parent"]["url"],
                         "/tender-selection/settings/?tab=filters")

    def test_root_and_equal_collections(self):
        self.assertIsNone(self.nav("/")["parent"])
        incoming = self.nav("/tender-selection/", session={"ts_last_view": "list"})
        trading = self.nav("/tender-selection/?view=kanban")
        self.assertEqual(incoming["parent"]["url"], "/")
        self.assertEqual(trading["parent"]["url"], "/")
        self.assertNotEqual(incoming["current"]["scope"], trading["current"]["scope"])
        self.assertEqual(incoming["current"]["url"], "/tender-selection/?view=list")
        for url in ("/data/", "/data/?tab=capabilities", "/cash/", "/calculator/", "/finance/calculation/", "/orders/"):
            self.assertEqual(self.nav(url)["parent"]["url"], "/")

    def test_financial_accounting_is_part_of_salary(self):
        nav = self.nav("/payroll/", {"period": SimpleNamespace(code="2026-11")})
        self.assertEqual(nav["parent"]["url"], "/finance/calculation/?period=2026-11")
        self.assertEqual(nav["parent"]["label"], "Зарплата")

    def test_archive_retains_origin_when_stage_filter_changes(self):
        for stage in ("incoming", "lost", "won", ""):
            self.assertEqual(self.nav("/tender-selection/archive/?return_to=incoming&stage=" + stage)["parent"]["url"],
                             "/tender-selection/?view=list")
        self.assertEqual(self.nav("/tender-selection/archive/?return_to=board&stage=incoming")["parent"]["url"],
                         "/tender-selection/?view=kanban")

    def test_dynamic_parents_use_page_objects_and_permissions(self):
        tender = SimpleNamespace(pk=42, review="interesting", UNREVIEWED="unreviewed")
        board = SimpleNamespace(pk=7, name="Производство")
        card = SimpleNamespace(board=board)
        self.assertEqual(self.nav("/tenders/boards/cards/8/task/", {"card": card})["parent"]["url"],
                         "/tenders/boards/?board=7")
        self.assertEqual(self.nav("/tenders/boards/cards/8/task/", {"card": card})["parent"]["label"],
                         "Производство")
        self.assertEqual(self.nav("/tender-selection/42/?return_to=incoming", {"tender": tender})["parent"]["url"],
                         "/tender-selection/?view=list")
        self.assertEqual(self.nav("/tender-selection/42/", {"tender": tender})["parent"]["url"],
                         "/tender-selection/?view=kanban")
        self.assertEqual(self.nav("/tender-selection/42/?from=archive&return_to=incoming", {"tender": tender, "back_to_archive": True})["parent"]["url"],
                         "/tender-selection/archive/?return_to=incoming")
        self.assertEqual(self.nav("/orders/9/", admin=False)["parent"]["url"], "/orders/")
        self.assertEqual(self.nav("/tenders/production/base/providers/3/")["parent"]["url"], "/data/?tab=counterparties")
        binding = SimpleNamespace(link=SimpleNamespace(counterparty_id=3))
        self.assertEqual(self.nav("/tenders/production/base/providers/calculator/4/", {"binding": binding})["parent"]["url"],
                         "/tenders/production/base/providers/3/")


@override_settings(SECURE_SSL_REDIRECT=False)
class NavigationRenderingTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("navigation-admin", password="x")
        self.client.force_login(self.user)

    def test_shared_header_has_parent_label_and_no_history_interceptor(self):
        for path in ("/tender-selection/settings/", "/tender-selection/settings/?tab=monitor"):
            response = self.client.get(path, HTTP_REFERER="http://testserver/tender-selection/settings/")
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'href="/tender-selection/?view=list" data-navigation-back')
            self.assertContains(response, "← Входящие")
            self.assertNotContains(response, 'const localBack = document.querySelector')
            self.assertNotContains(response, 'data-navigation-back>← Назад')
        response = self.client.get("/data/")
        self.assertContains(response, 'href="/" data-navigation-home>← На главную</a>', count=1)
        self.assertNotContains(response, 'data-navigation-back data-navigation-scope')
        response = self.client.get("/tender-selection/settings/?workspace=1")
        self.assertNotContains(response, 'class="app-navigation"')
        self.assertNotContains(response, 'core/navigation.js')

    def test_incoming_toolbar_does_not_show_obsolete_filter_summary(self):
        response = self.client.get(reverse("tender_selection:list") + "?view=list")
        self.assertContains(response, reverse("tender_selection:settings"))
        self.assertContains(response, 'class="ts-refresh__settings"')
        self.assertContains(response, "<span>Настройки</span>")
        self.assertNotContains(response, 'class="ts-refresh__params"')

    def test_tenders_and_boards_are_separate_top_level_apps(self):
        for view in ("list", "kanban"):
            response = self.client.get(reverse("tender_selection:list") + "?view=" + view)
            self.assertContains(response, "<h1>Тендеры</h1>", html=True)
            self.assertContains(response, 'aria-label="Раздел тендеров"')
            nav_html = response.content.decode().split('aria-label="Раздел тендеров"', 1)[1].split("</nav>", 1)[0]
            self.assertIn("Входящие", nav_html)
            self.assertIn("Торги", nav_html)
            self.assertNotIn("Доски", nav_html)
            self.assertContains(response, 'data-app-switch="boards"')
        boards = self.client.get(reverse("workboard_list"))
        self.assertContains(boards, "<h1>Доски</h1>", html=True)
        self.assertContains(boards, "<title>Доски</title>", html=True)
        self.assertNotContains(boards, 'aria-label="Раздел тендеров"')
        self.assertContains(boards, 'data-app-switch="tenders"')
        self.assertContains(boards, 'aria-label="Выбор доски"')

    def test_global_switcher_respects_roles_and_embedded_pages(self):
        manager = get_user_model().objects.create_user("navigation-manager", password="x")
        self.client.force_login(manager)
        response = self.client.get(reverse("workboard_list"))
        self.assertContains(response, 'data-app-switch="boards"')
        self.assertContains(response, 'data-app-switch="orders"')
        self.assertNotContains(response, 'data-app-switch="tenders"')
        self.assertNotContains(response, 'data-app-switch="data"')
        self.assertNotContains(response, 'data-app-switch="payroll"')
        self.assertNotContains(self.client.get(reverse("workboard_list") + "?workspace=1"), "data-app-switcher")

    def test_salary_is_the_single_entry_to_payroll_for_admin(self):
        home = self.client.get("/")
        self.assertContains(home, "Зарплата и прибыль")
        self.assertNotContains(home, 'class="card" href="/payroll/"')
        salary = self.client.get(reverse("finance:calculation"))
        self.assertContains(salary, 'data-app-switch="salary"')
        self.assertNotContains(salary, 'data-app-switch="payroll"')
        self.assertContains(salary, "Финансовый учёт")
        accounting = self.client.get(reverse("payroll:index") + "?period=2026-11")
        self.assertContains(accounting, 'href="/finance/calculation/?period=2026-11" data-navigation-back')
        self.assertContains(accounting, "← Зарплата")
