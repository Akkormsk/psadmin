"""Local EIS discovery rules. No network, AI or database access."""
import hashlib
import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .filtering import parse_terms, _norm

METHODS = (
    ("epNotificationEF2020", "Электронный аукцион"),
    ("epNotificationEZK2020", "Электронный запрос котировок"),
    ("epNotificationEOK2020", "Электронный конкурс"),
    ("epNotificationEZT2020", "Электронная закупка (ч. 12 ст. 93)"),
)
SOURCES = (("eis", "ЕИС"), ("eat", "ЕАТ «Берёзка»"))
EAT_MODES = (("active", "Действующие закупки"), ("planned", "Текущие и запланированные закупки"))
WORDS = ("title_plus", "title_minus", "items_plus", "items_minus")
# Official public KLADR snapshot verified on TEST, not the legacy region mapping.
def region_directory():
    return json.loads(Path(__file__).with_name("eis_regions.json").read_text(encoding="utf-8"))["regions"]

def direct_mode():
    return os.getenv("EIS_DIRECT_INTAKE") == "1"

def source_network_enabled():
    # Allows a shared credential to have a single live request budget during cutover.
    if os.getenv("TENDER_SOURCE_NETWORK_ENABLED","1")!="1":
        return False
    if os.getenv("PSADMIN_INTAKE_SHARED_QUOTA_REQUIRED")=="1":
        from .intake_shared_budget import ready
        return ready()
    return True

def default_scope():
    from .intake_registry import scope_defaults
    return scope_defaults()

def eis_selected(scope):
    from .intake_registry import selected
    return selected(scope,"eis")

def default_rules():
    return {**dict.fromkeys(WORDS, ""), "min_price": "", "max_price": "", "okpd2": [], "active_only": True}

def rules_version(rules):
    return hashlib.sha256(json.dumps(rules, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

def matches(texts, terms):
    normalized = [_norm(t) for t in texts]
    return ["+".join(parts) for parts in terms
            if any(all(part in text for part in parts) for text in normalized)]

class LocalFilter:
    def __init__(self, rules):
        self.rules = {**default_rules(), **rules}
        self.terms = {name: parse_terms(self.rules[name]) for name in WORDS}
        self.version = rules_version(self.rules)

    def decide(self, facts, now):
        # Each composed rule matches within a single field / item, not a synthetic
        # concatenation of unrelated positions. Alternatives are OR across fields.
        title = [facts.get("title") or ""]
        items = facts.get("item_names") or []
        hits = {name: matches(title if name.startswith("title") else items, self.terms[name])
                for name in WORDS}
        if hits["title_minus"] or hits["items_minus"]:
            return "minus_words", hits
        if not (hits["title_plus"] or hits["items_plus"]):
            return "no_plus_match", hits
        if self.rules["active_only"]:
            deadline = facts.get("deadline")
            if deadline is None:
                return "deadline_unknown", hits
            if deadline <= now:
                return "expired", hits
        if self.rules["min_price"] or self.rules["max_price"]:
            price = facts.get("price")
            if price is None:
                return "price_unknown", hits
            try:
                price = Decimal(str(price))
                if not price.is_finite():
                    return "price_unknown", hits
            except (InvalidOperation, ValueError):
                return "price_unknown", hits
            if ((self.rules["min_price"] and price < Decimal(self.rules["min_price"])) or
                (self.rules["max_price"] and price > Decimal(self.rules["max_price"]))):
                return "price", hits
        if self.rules["okpd2"] and not facts.get("okpd2"):
            return "okpd2_unknown", hits
        if self.rules["okpd2"] and not any(str(code).startswith(prefix)
               for code in facts.get("okpd2", []) for prefix in self.rules["okpd2"]):
            return "okpd2", hits
        return "", hits
