"""UI-only settings and read-only monitoring. Never contacts EIS."""
from datetime import timedelta
from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.core.paginator import Paginator
from django.core.cache import cache
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.shortcuts import render, redirect
from django.utils import timezone
from .eis_intake_rules import METHODS, WORDS, SOURCES, EAT_MODES, eis_selected, default_scope, default_rules, region_directory
from .models import EisIntakeSettings, EisWordPreset, EisCollectionCell, EisRequestReceipt, TenderHistory

class IntakeForm(forms.Form):
    sources = forms.MultipleChoiceField(label="Источники закупок", choices=SOURCES, required=False, widget=forms.CheckboxSelectMultiple)
    eat_modes = forms.MultipleChoiceField(label="Режим сбора ЕАТ", choices=EAT_MODES, required=False, widget=forms.CheckboxSelectMultiple)
    methods = forms.MultipleChoiceField(label="Способы закупок 44-ФЗ", choices=METHODS, required=False, widget=forms.CheckboxSelectMultiple)
    regions = forms.MultipleChoiceField(label="Регионы", required=False, widget=forms.CheckboxSelectMultiple)
    window_days = forms.IntegerField(label="Глубина первого обхода, суток", required=False, min_value=1, max_value=365)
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
        if "eis" in data.get("sources", []):
            if not data.get("methods"):
                self.add_error("methods", "Выберите хотя бы один способ закупок.")
            if not data.get("window_days"):
                self.add_error("window_days", "Укажите глубину обхода.")
        if "eat" in data.get("sources", []) and not data.get("eat_modes"):
            self.add_error("eat_modes", "Выберите режим сбора ЕАТ.")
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
        new_scope = {**scope, "sources":data["sources"]}
        if "eis" in data["sources"]:
            new_scope.update({k:data[k] for k in ("methods","regions","window_days")})
        if "eat" in data["sources"]:
            new_scope["eat_modes"] = data["eat_modes"]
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
        messages.success(request, "Настройки сохранены. ЕАТ пока не запускается: интеграция готовится.")
        return redirect("tender_selection:settings")
    presets = list(EisWordPreset.objects.order_by("name").values("id","name","words"))
    return render(request, "tender_selection/eis_settings.html", {"form":form,"config":config,
        "presets":presets,"region_count":len(region_directory()),"scope":scope,"tab":"filters"})

def monitor_status(config, scope, now):
    # The short-lived shared-in-process cache bounds the number of aggregate
    # reads when multiple browser tabs are open. No provider/network requests.
    cells = EisCollectionCell.objects.filter(document_type__in=scope["methods"])
    if scope["regions"]:
        cells = cells.filter(region__in=scope["regions"])
    def read():
        states = dict(cells.values("state").annotate(n=Count("id")).values_list("state","n"))
        active = EisRequestReceipt.objects.filter(at__gte=now-timedelta(hours=1),at__lte=now).exclude(kind="quota_block")
        quota = active.aggregate(hour=Count("pk"),minute=Count("pk",filter=Q(at__gte=now-timedelta(minutes=1))))
        return {"states":states,"total_cells":sum(states.values()),"done_cells":states.get("done",0),**quota}
    status={"config":config,"scope":scope,"eis_selected":eis_selected(scope),"region_count":len(scope["regions"]) or len(region_directory()),
            **cache.get_or_set("eis:monitor:status:v2:"+",".join(sorted(scope["methods"]))+":"+ ",".join(sorted(scope["regions"])),read,timeout=5)}
    from .intake_monitor import source_cards
    status["source_cards"]=source_cards(config,scope,status)
    return status

def monitor_statistics(observed, days, source="all"):
    def read():
        admission = Q(filter_snapshot__intake__admitted=True)
        rejection = Q(tender__isnull=True,filtered_out=True)
        daily = list(observed.annotate(day=TruncDate("eis_observed_at")).values("day").annotate(
            total=Count("pk"),admitted=Count("pk",filter=admission),
            rejected=Count("pk",filter=rejection)).order_by("day"))
        peak=max(1,max((r["total"] for r in daily),default=0))
        for row in daily:
            row["width"]=round(row["total"]*100/peak,2)
            row["admitted_share"]=round(row["admitted"]*100/max(1,row["total"]),2)
        reasons=list(observed.filter(rejection).values("reason_code").annotate(n=Count("pk")).order_by("-n"))
        from .eis_intake_store import REASONS
        for row in reasons:
            row["label"]=REASONS.get(row["reason_code"],row["reason_code"])
        return {"daily":daily,"reasons":reasons,"observed":sum(r["total"] for r in daily),
                "admitted":sum(r["admitted"] for r in daily),"rejected":sum(r["rejected"] for r in daily)}
    return cache.get_or_set("intake:monitor:stats:v2:"+source+":"+str(days),read,timeout=30)

def monitor_page(request, config, scope):
    now=timezone.now()
    try:
        days=int(request.GET.get("days",7))
    except (TypeError,ValueError):
        days=7
    days=min(max(days,1),365)
    status=monitor_status(config,scope,now)
    source=request.GET.get("source","all")
    if source not in dict(SOURCES):
        source="all"
    observed=TenderHistory.objects.filter(eis_observed_at__gte=now-timedelta(days=days),source__in=dict(SOURCES))
    if source!="all":
        observed=observed.filter(source=source)
    if request.method=="GET" and request.GET.get("live")=="1":
        result={"status_html":render_to_string("tender_selection/_eis_monitor_status.html",status)}
        if request.GET.get("stats")=="1":
            result["stats_html"]=render_to_string("tender_selection/_eis_monitor_stats.html",monitor_statistics(observed,days,source))
        response=JsonResponse(result)
        response["Cache-Control"]="no-store"
        return response
    page=None
    if request.GET.get("excluded")=="1":
        rejected=observed.filter(tender__isnull=True,filtered_out=True)
        page=Paginator(rejected.order_by("-eis_observed_at","-pk").only(
            "purchase_number","title","reason_text","max_price","collecting_finished_at","source_url"),50).get_page(request.GET.get("page"))
    return render(request,"tender_selection/eis_settings.html",{"tab":"monitor","days":days,"page":page,"monitor_source":source,"monitor_sources":SOURCES,
                  **status,**monitor_statistics(observed,days,source)})
