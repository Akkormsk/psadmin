"""UI-only settings and read-only monitoring. Never contacts EIS."""
from datetime import timedelta
from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.core.paginator import Paginator
from django.shortcuts import render, redirect
from django.utils import timezone
from .eis_intake_rules import METHODS, WORDS, default_scope, default_rules, region_directory
from .models import EisIntakeSettings, EisWordPreset, EisCollectionCell, EisRequestReceipt, TenderHistory

class IntakeForm(forms.Form):
    methods = forms.MultipleChoiceField(label="Способы закупок 44-ФЗ", choices=METHODS, widget=forms.CheckboxSelectMultiple)
    regions = forms.MultipleChoiceField(label="Регионы", required=False, widget=forms.CheckboxSelectMultiple)
    window_days = forms.IntegerField(label="Глубина первого обхода, суток", min_value=1, max_value=365)
    title_plus = forms.CharField(label="Плюс-слова", required=False, widget=forms.Textarea(attrs={"rows":3}))
    title_minus = forms.CharField(label="Минус-слова", required=False, widget=forms.Textarea(attrs={"rows":3}))
    items_plus = forms.CharField(label="Плюс-слова", required=False, widget=forms.Textarea(attrs={"rows":3}))
    items_minus = forms.CharField(label="Минус-слова", required=False, widget=forms.Textarea(attrs={"rows":3}))
    min_price = forms.DecimalField(label="НМЦК от, ₽", min_value=0, max_digits=16, decimal_places=2, required=False)
    max_price = forms.DecimalField(label="НМЦК до, ₽", min_value=0, max_digits=16, decimal_places=2, required=False)
    okpd2 = forms.CharField(label="Коды ОКПД2", required=False)
    active_only = forms.BooleanField(label="Только открытая подача заявок", required=False)
    preset_name = forms.CharField(required=False, max_length=150)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["regions"].choices = [(r["code"], r["name"]) for r in region_directory()]

    def clean(self):
        import re
        data = super().clean()
        low, high = data.get("min_price"), data.get("max_price")
        if low is not None and high is not None and low > high:
            self.add_error("max_price", "Максимум меньше минимума.")
        codes = [x.strip() for x in re.split(r"[,\n]+", data.get("okpd2") or "") if x.strip()]
        if any(not re.fullmatch(r"\d+(?:\.\d+)*", code) for code in codes):
            self.add_error("okpd2", "Укажите корректные цифровые коды через запятую.")
        data["okpd2"] = list(dict.fromkeys(codes))
        return data

def settings_page(request):
    config = EisIntakeSettings.load()
    scope = {**default_scope(), **config.scope}
    rules = {**default_rules(), **config.rules}
    if request.GET.get("tab") == "monitor":
        return monitor_page(request, config, scope)
    form = IntakeForm(request.POST or None, initial={**scope, **rules, "okpd2": ", ".join(rules["okpd2"])})
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        new_scope = {"laws":["fz44"], **{k:data[k] for k in ("methods","regions","window_days")}}
        new_rules = {**{k:data[k] for k in WORDS}, "okpd2":data["okpd2"], "active_only":data["active_only"]}
        for key in ("min_price","max_price"):
            new_rules[key] = str(data[key]) if data[key] is not None else ""
        with transaction.atomic():
            config = EisIntakeSettings.objects.select_for_update().get(pk=1)
            config.scope, config.rules = new_scope, new_rules
            config.save(update_fields=["scope","rules"])
            if data["preset_name"].strip():
                EisWordPreset.objects.update_or_create(name=data["preset_name"].strip(),
                    defaults={"words":{k:data[k] for k in WORDS}})
        messages.success(request, "Настройки сохранены. Сохранение не запускает обращения к ЕИС.")
        return redirect("tender_selection:settings")
    presets = list(EisWordPreset.objects.order_by("name").values("id","name","words"))
    return render(request, "tender_selection/eis_settings.html", {"form":form,"config":config,
        "presets":presets,"region_count":len(region_directory()),"scope":scope,"tab":"filters"})

def monitor_page(request, config, scope):
    now = timezone.now()
    try:
        days = int(request.GET.get("days", 7))
    except (TypeError, ValueError):
        days = 7
    days = min(max(days,1),365)
    since = now - timedelta(days=days)
    index = TenderHistory.objects.filter(eis_observed_at__isnull=False)
    observed = index.filter(eis_observed_at__gte=since)
    # Count actual direct-filter admissions, not pre-existing or manually linked cards.
    # The stored decision also survives archiving/deletion of the working card.
    admission = Q(filter_snapshot__intake__admitted=True)
    daily = list(observed.annotate(day=TruncDate("eis_observed_at")).values("day").annotate(
        total=Count("pk"), admitted=Count("pk",filter=admission),
        rejected=Count("pk",filter=Q(tender__isnull=True,filtered_out=True))).order_by("day"))
    peak = max(1,max((r["total"] for r in daily), default=0))
    for row in daily:
        row["width"] = round(row["total"] * 100 / peak, 2)
        row["admitted_share"] = round(row["admitted"] * 100 / max(1,row["total"]), 2)
    states = dict(EisCollectionCell.objects.values("state").annotate(n=Count("id")).values_list("state","n"))
    active = EisRequestReceipt.objects.filter(at__gte=now-timedelta(hours=1),at__lte=now).exclude(kind="quota_block")
    rejected = observed.filter(tender__isnull=True,filtered_out=True)
    reasons = list(rejected.values("reason_code").annotate(n=Count("pk")).order_by("-n"))
    from .eis_intake_store import REASONS
    for row in reasons:
        row["label"] = REASONS.get(row["reason_code"],row["reason_code"])
    page = None
    if request.GET.get("excluded") == "1":
        page = Paginator(rejected.order_by("-eis_observed_at","-pk").only(
            "purchase_number","title","reason_text","max_price","collecting_finished_at","source_url"), 50).get_page(request.GET.get("page"))
    return render(request,"tender_selection/eis_settings.html",{"tab":"monitor","config":config,
        "scope":scope,"days":days,"region_count":len(scope["regions"]) or len(region_directory()),
        "minute":active.filter(at__gte=now-timedelta(minutes=1)).count(),"hour":active.count(),
        "observed":observed.count(),"admitted":observed.filter(admission).count(),
        "rejected":rejected.count(),"daily":daily,"reasons":reasons,"states":states,
        "total_cells":sum(states.values()),"done_cells":states.get("done",0),"page":page})
