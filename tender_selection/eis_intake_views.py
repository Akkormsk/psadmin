"""UI-only settings and read-only monitoring. Never contacts EIS."""
from datetime import timedelta
import hashlib
import json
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
from .eis_intake_rules import WORDS, default_scope, default_rules
from .intake_registry import adapters,source_choices,selected
from .models import EisIntakeSettings, EisWordPreset, EisCollectionCell, EisRequestReceipt, TenderHistory

class IntakeForm(forms.Form):
    sources = forms.MultipleChoiceField(label="Источники закупок", required=False, widget=forms.CheckboxSelectMultiple)
    title_plus = forms.CharField(label="Плюс-слова", required=False, widget=forms.Textarea(attrs={"rows":3}))
    title_minus = forms.CharField(label="Минус-слова", required=False, widget=forms.Textarea(attrs={"rows":3}))
    items_plus = forms.CharField(label="Плюс-слова", required=False, widget=forms.Textarea(attrs={"rows":3}))
    items_minus = forms.CharField(label="Минус-слова", required=False, widget=forms.Textarea(attrs={"rows":3}))
    min_price = forms.DecimalField(label="НМЦК от, ₽", min_value=0, max_digits=16, decimal_places=2, required=False)
    max_price = forms.DecimalField(label="НМЦК до, ₽", min_value=0, max_digits=16, decimal_places=2, required=False)
    okpd2 = forms.CharField(label="Коды ОКПД2", required=False)
    active_only = forms.BooleanField(label="Только открытая подача заявок", required=False)
    preset_name = forms.CharField(required=False, max_length=150)

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["sources"].choices=source_choices()
        for adapter in adapters():
            for spec in adapter.settings():
                if spec.kind in ("checkbox","disclosure"):
                    field=forms.MultipleChoiceField(label=spec.label,choices=spec.choices,required=False,widget=forms.CheckboxSelectMultiple,help_text=spec.help)
                elif spec.kind=="number":
                    field=forms.IntegerField(label=spec.label,required=False,min_value=spec.minimum,max_value=spec.maximum,help_text=spec.help)
                elif spec.kind=="choice":
                    field=forms.ChoiceField(label=spec.label,required=False,choices=spec.choices,help_text=spec.help)
                else:
                    field=forms.CharField(label=spec.label,required=False,help_text=spec.help)
                self.fields[spec.name]=field
    def source_blocks(self):
        return [{"key":a.key,"label":a.label,"description":a.description,
                 "fields":[{"field":self[s.name],"kind":s.kind} for s in a.settings()]}
                for a in adapters()]
    def clean(self):
        import re
        data=super().clean()
        for adapter in adapters():
            if adapter.key not in data.get("sources",[]):continue
            for spec in adapter.settings():
                if spec.required and not data.get(spec.name):
                    self.add_error(spec.name,"Заполните настройку источника.")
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
        from .manual_collection import running
        if running():
            messages.error(request,"Дождитесь завершения разового обхода перед изменением настроек.")
            return redirect("tender_selection:settings")
        data = form.cleaned_data
        new_scope = {**scope, "sources":data["sources"]}
        for adapter in adapters():
            if adapter.key in data["sources"]:
                new_scope.update({spec.name:data[spec.name] for spec in adapter.settings()})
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
        messages.success(request, "Настройки сохранены. Для новых источников требуется отдельное разрешение на сбор.")
        return redirect("tender_selection:settings")
    presets = list(EisWordPreset.objects.order_by("name").values("id","name","words"))
    from .collector_control import status as collector_status
    return render(request, "tender_selection/eis_settings.html", {"collector":collector_status(),"form":form,"config":config,
        "presets":presets,"source_blocks":form.source_blocks(),"scope":scope,"tab":"filters"})

def monitor_status(config,scope,now):
    from .intake_monitor import source_cards
    from .collector_control import status as collector_status
    collector = collector_status()
    cards = source_cards(config,scope,now)
    if collector["actual"] in {"stopped", "stopping", "starting", "blocked", "error"}:
        for card in cards:
            card["state"] = {"stopped":"Сбор остановлен","stopping":"Остановка","starting":"Запуск","blocked":"Запуск заблокирован","error":"Ошибка сборщика"}[collector["actual"]]
            card["tone"] = "warning" if collector["actual"] in {"blocked", "error"} else "neutral"
            card["detail"] = collector["detail"]
            card["metrics"] = [m for m in card["metrics"] if m["label"] not in {"Память общего сборщика", "Параллельных задач"}]
    return {"config":config,"scope":scope,"source_cards":cards,"collector":collector}

def monitor_statistics(observed, days, source="all", revision=""):
    def read():
        admission = Q(filter_snapshot__intake__admitted=True)
        rejection = Q(filtered_out=True,decision_source="auto")
        daily = list(observed.annotate(day=TruncDate("eis_observed_at")).values("day").annotate(
            total=Count("pk"),admitted=Count("pk",filter=admission),
            rejected=Count("pk",filter=rejection),pending=Count("pk",filter=Q(reason_code="needs_details"))).order_by("day"))
        peak=max(1,max((r["total"] for r in daily),default=0))
        for row in daily:
            row["width"]=round(row["total"]*100/peak,2)
            row["admitted_share"]=round(row["admitted"]*100/max(1,row["total"]),2)
        reasons=list(observed.filter(rejection).values("reason_code").annotate(n=Count("pk")).order_by("-n"))
        from .eis_intake_store import REASONS
        for row in reasons:
            row["label"]=REASONS.get(row["reason_code"],row["reason_code"])
        return {"daily":daily,"reasons":reasons,"observed":sum(r["total"] for r in daily),
                "admitted":sum(r["admitted"] for r in daily),"rejected":sum(r["rejected"] for r in daily),"pending":sum(r["pending"] for r in daily)}
    return cache.get_or_set("intake:monitor:stats:v3:"+source+":"+str(days)+":"+revision,read,timeout=30)

def monitor_page(request, config, scope):
    now=timezone.now()
    try:
        days=int(request.GET.get("days",7))
    except (TypeError,ValueError):
        days=7
    days=min(max(days,1),365)
    status=monitor_status(config,scope,now)
    source=request.GET.get("source","all")
    if source not in dict(source_choices()):
        source="all"
    observed=TenderHistory.objects.filter(eis_observed_at__gte=now-timedelta(days=days),source__in=dict(source_choices()))
    if source!="all":
        observed=observed.filter(source=source)
    # Completion events, filter edits and the rolling time window invalidate the
    # statistics independently of the short UI heartbeat. No source requests.
    runtime=config.controller.get("providers",{})
    relevant={k:p.get("last_result",{}).get("at") for k,p in runtime.items() if source=="all" or source==k}
    stats_revision=hashlib.sha256(json.dumps([relevant,config.rules,scope,now.replace(minute=0,second=0,microsecond=0).isoformat()],sort_keys=True).encode()).hexdigest()
    if request.method=="GET" and request.GET.get("live")=="1":
        html=render_to_string("tender_selection/_eis_monitor_status.html",status)
        revision=hashlib.sha256(html.encode()).hexdigest()
        result={"status_revision":revision,"stats_revision":stats_revision,"checked_at":now.isoformat()}
        if request.GET.get("status_revision")!=revision:
            result["status_html"]=html
        if request.GET.get("stats")=="1" or ("stats_revision" in request.GET and request.GET.get("stats_revision")!=stats_revision):
            result["stats_html"]=render_to_string("tender_selection/_eis_monitor_stats.html",monitor_statistics(observed,days,source,stats_revision))
        response=JsonResponse(result)
        response["Cache-Control"]="no-store"
        return response
    page=None
    if request.GET.get("excluded")=="1":
        rejected=observed.filter(filtered_out=True,decision_source="auto")
        page=Paginator(rejected.order_by("-eis_observed_at","-pk").only(
            "purchase_number","title","reason_text","max_price","collecting_finished_at","source_url"),50).get_page(request.GET.get("page"))
    return render(request,"tender_selection/eis_settings.html",{"tab":"monitor","days":days,"page":page,"monitor_source":source,"monitor_sources":source_choices(),
                  **status,"stats_revision":stats_revision,**monitor_statistics(observed,days,source,stats_revision)})
