from datetime import timedelta
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from .eis_intake_rules import LocalFilter, default_rules, region_directory, default_scope
from .models import EisIntakeSettings, EisWordPreset

class RulesTests(SimpleTestCase):
    def setUp(self):
        self.now = timezone.now()
        self.facts = dict(title="Поставка сувениров", item_names=["Термос", "Блокнот"], deadline=self.now+timedelta(days=3), price="15000", okpd2=["17.23.13"])
    def decide(self, **rules):
        return LocalFilter({**default_rules(), **rules}).decide(self.facts,self.now)[0]
    def test_empty_and_substring(self):
        self.assertEqual(self.decide(), "no_plus_match")
        self.assertEqual(self.decide(title_plus="СУВЕНИР"), "")
        self.assertEqual(self.decide(items_plus="термос"), "")
    def test_minus_priority_and_separate_scopes(self):
        self.assertEqual(self.decide(title_plus="сувенир", items_minus="блокнот"), "minus_words")
        self.assertEqual(self.decide(title_plus="сувенир", title_minus="термос"), "")
        self.assertEqual(self.decide(items_plus="термос+блокнот"), "no_plus_match")
    def test_price_code_deadline(self):
        self.assertEqual(self.decide(title_plus="сувенир", min_price="20000"), "price")
        self.assertEqual(self.decide(title_plus="сувенир", okpd2=["18"]), "okpd2")
        self.facts["deadline"]=self.now
        self.assertEqual(self.decide(title_plus="сувенир"), "expired")
    def test_scope(self):
        self.assertEqual(len(region_directory()),90)
        self.assertEqual(len(default_scope()["methods"]),4)

class SettingsTests(TestCase):
    def test_closed_defaults(self):
        config=EisIntakeSettings.load()
        self.assertFalse(config.enabled)
        self.assertEqual(config.rules["title_plus"],"")
        self.assertEqual(config.rules["items_plus"],"")
        self.assertEqual(config.rules["title_minus"],"")
        self.assertEqual(config.rules["items_minus"],"")
