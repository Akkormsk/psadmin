"""Assistant settings center. All actions remain scoped to the owner and active grant."""
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from .external_agent_access import _active_grants, available_modes, engine_id
from .models import AssistantProfile, AssistantSkill, AssistantMemory
from .assistant_memory import edit_memory, memory_context
from . import timeweb_management

SECTIONS = [
    ("agent", "Агент и модель"), ("instructions", "Основные инструкции"),
    ("skills", "Навыки"), ("integrations", "Интеграции и доступ"),
    ("memory", "Память"), ("tools", "Инструменты"), ("usage", "Расходы и статистика"),
]
SHEET_NAME = "Листовая печать"
SHEET_WHEN = "Расчёт цифровой листовой печати: визитки, листовки, блокноты, календари, готовые отпечатки A3/A4."
SHEET_RULES = """Выбирай материалы и оборудование из действующего прайса PSADMIN. SRA3 — основной полуфабрикат, A4/A3 — преимущественно готовые форматы. Проверяй поля оборудования, вылеты, ориентацию и раскладку; не придумывай полезную площадь. Запас бумаги 5%, округление вверх до целого листа. Количество отпечатков определяй по листам и числу печатаемых сторон. Xerox — полноцветная печать; Konica — чёрно-белая или цветная с минимальной заливкой. Если характер заливки неизвестен, уточни или явно обозначь допущение.

Определи необходимые ручные операции: подготовка, резка, биговка, брошюровка, сборка. Предварительные нормативы, пока не выделены в отдельную таблицу: подготовка 0,5 ч, резка небольшой партии 0,5 ч, биговка 150 шт/ч, сборка 100 шт/ч, брошюровка с перфорацией 50 шт/ч. Для крупных партий уточняй объём операций, не считай время свободной автоматической работы как ручной труд. Сумму округляй вверх до 0,5 ч. Не дублируй операции. Ориентиры: 500 визиток — около часа, 300 блокнотов/календарей — примерно 6–8 часов в зависимости от технологии.

Используй актуальные позиции прайса и штатный ACTION калькулятора; не считай цену вручную и не выдумывай НДС. Если расчёт не выполнен инструментом, сообщи об этом. Покажи исходные допущения и результат калькулятора."""
PROACTIVITY = {
    "important": "Когда в текущей переписке владелец подтверждает важное новое устойчивое правило, уточняет прежнее правило или сообщает значимый повторяемый факт, предложи в конце ответа не более одного конкретного запоминания или изменения навыка.",
    "corrections": "Только при явном исправлении владельцем устойчивого правила предложи в конце ответа не более одного конкретного обновления навыка или памяти.",
}


def chat_settings(grant_id):
    grant = _active_grants().filter(pk=grant_id).first()
    if grant is None:
        return ""
    profile = AssistantProfile.objects.filter(grant_id=grant_id).first()
    parts = []
    if profile and profile.instructions.strip():
        parts.append("Настройки владельца: " + profile.instructions.strip())
    if profile and profile.proactivity in PROACTIVITY:
        parts.append(PROACTIVITY[profile.proactivity] + " Назови конкретный факт или правило, зачем оно пригодится и куда сохранить. Не предлагай запоминать разовые сделки, цены, статусы, секреты, персональные данные или непроверенные предположения. Не повторяй отвергнутые предложения в этой беседе. Не утверждай, что память или навык обновлены до подтверждения владельца в карточке PSADMIN.")
    from .assistant_learning import LEARNING_PROTOCOL
    parts.append(LEARNING_PROTOCOL)
    if not profile or profile.proactivity == "off":
        parts.append("Проактивность выключена: предложения только по явной просьбе владельца.")
    memory = memory_context(grant.owner_id)
    if memory:
        parts.append(memory)
    return "\n\n".join(parts)


def _text(request, field, limit, required=False):
    val = request.POST.get(field, "").strip()
    if len(val) > limit or (required and not val):
        raise ValueError("Проверьте заполнение полей и длину текста.")
    return val


def _url(gid, section):
    return reverse("assistant_center") + f"?grant={gid}&section={section}"


@login_required
@never_cache
@sensitive_post_parameters("management_token", "api_token")
@require_http_methods(["GET", "POST"])
def center(request):
    if not request.user.is_active or not request.user.is_superuser:
        raise PermissionDenied
    section = request.GET.get("section", "agent")
    if section == "integrations":
        from .views import _integrations
        return _integrations(request, SECTIONS)
    if section == "proactivity":
        section = "instructions"
    modes = available_modes(request.user)
    grants = list(_active_grants(request.user).filter(pk__in=[engine_id(k) for k in modes]).select_related("agent_connection").order_by("pk"))
    if section not in dict(SECTIONS):
        section = "agent"
    selected = request.GET.get("grant")
    grant = None
    if selected:
        grant = get_object_or_404(_active_grants(request.user).filter(pk__in=[g.pk for g in grants]), pk=selected) if selected.isdigit() and len(selected) <= 18 else None
        if grant is None:
            raise PermissionDenied
        grant = next(g for g in grants if g.pk == grant.pk)
    elif grants:
        from tenders.agent_mode import configured_mode
        active = engine_id(configured_mode(request.user))
        grant = next((g for g in grants if g.pk == active), grants[0])
    profile = AssistantProfile.objects.filter(grant=grant).first() if grant else None
    error = ""
    if request.method == "POST" and section == "memory":
        try:
            edit_memory(request.user, request.POST)
        except ValueError as exc:
            error = str(exc)
        if not error:
            url = reverse("assistant_center") + "?section=memory"
            if request.GET.get("workspace") == "1":
                url += "&workspace=1"
            return redirect(url)
    elif request.method == "POST":
        if not grant:
            raise PermissionDenied
        action = request.POST.get("action")
        try:
            # Serialize owner edits/publish for this integration. Errors are caught INSIDE
            # the transaction so confirmed remote IDs and uncertainty flags survive.
            with transaction.atomic():
                locked = _active_grants(request.user).select_for_update().get(pk=grant.pk)
                from .models import ExternalAgentConnection
                connection = ExternalAgentConnection.objects.filter(grant=locked, owner=request.user).first()
                if connection is None:
                    raise PermissionDenied
                profile, _ = AssistantProfile.objects.get_or_create(grant=locked)
                try:
                    if action == "instructions":
                        profile.instructions = _text(request, "instructions", 12000)
                        profile.save(update_fields=["instructions", "updated_at"])
                    elif action == "proactivity":
                        mode = request.POST.get("proactivity")
                        if mode not in {"off", *PROACTIVITY}:
                            raise ValueError("Неизвестный режим.")
                        profile.proactivity = mode
                        profile.save(update_fields=["proactivity", "updated_at"])
                    elif action == "tool_switches":
                        if section != "tools":
                            raise ValueError("Откройте раздел инструментов.")
                        read = request.POST.get("read_enabled", "off")
                        write = request.POST.get("write_enabled", "off")
                        if read not in {"on", "off"} or write not in {"on", "off"}:
                            raise ValueError("Некорректный режим.")
                        profile.read_enabled = read == "on"
                        profile.write_enabled = write == "on"
                        profile.save(update_fields=["read_enabled", "write_enabled", "updated_at"])
                    elif action == "management":
                        if not request.is_secure():
                            raise PermissionDenied
                        timeweb_management.save_management(profile, connection.base_url, request.POST.get("management_token", ""))
                    elif action == "sheet_draft":
                        if not profile.skills.filter(name=SHEET_NAME).exists():
                            AssistantSkill.objects.create(profile=profile, name=SHEET_NAME, when_to_use=SHEET_WHEN, instruction=SHEET_RULES)
                    elif action == "skill_save":
                        sid = request.POST.get("skill_id")
                        skill = get_object_or_404(profile.skills, pk=sid) if sid else None
                        fields = {"name": _text(request, "name", 100, True), "when_to_use": _text(request, "when_to_use", 4000, True), "instruction": _text(request, "instruction", 24000, True)}
                        if skill:
                            if str(skill.revision) != request.POST.get("revision"):
                                raise ValueError("Навык уже изменён. Откройте актуальную версию.")
                            if any(getattr(skill, k) != v for k, v in fields.items()):
                                skill.history = skill.history + [{"revision": skill.revision, **{k: getattr(skill, k) for k in fields}}]
                                skill.revision += 1
                                for k, v in fields.items():
                                    setattr(skill, k, v)
                                skill.save()
                        else:
                            AssistantSkill.objects.create(profile=profile, **fields)
                    elif action in {"publish", "disable"}:
                        if not request.is_secure():
                            raise PermissionDenied
                        skill = get_object_or_404(profile.skills, pk=request.POST.get("skill_id"))
                        if str(skill.revision) != request.POST.get("revision"):
                            raise ValueError("Версия изменилась. Откройте актуальную версию.")
                        timeweb_management.publish(profile, skill, connection.base_url, disable=action == "disable")
                    else:
                        raise ValueError("Неизвестное действие.")
                except ValueError as exc:
                    error = str(exc)
            if not error:
                return redirect(_url(grant.pk, section))
        except (ValueError, AssistantProfile.DoesNotExist):
            error = "Не удалось сохранить настройки."
    skills = list(profile.skills.order_by("pk")) if profile else []
    from .mcp_access import tool_switches, permission_rows
    read_enabled, write_enabled = tool_switches(grant) if grant else (False, False)
    rows = permission_rows(request.user, grant.tools) if grant and section == "tools" else []
    counts = {kind: sum(cell["count"] for row in rows for cell in row["cells"] if cell["kind"] == kind) for kind in ("read", "write")}
    usage = {}
    if grant and section == "usage":
        from .assistant_usage import usage_context, export_response
        usage = usage_context(request, grant)
        if request.method == "GET" and request.GET.get("format") in {"json", "mcp"}:
            return export_response(usage)
    return render(request, "core/assistant_center.html", {"sections": SECTIONS, "section": section,
        "grants": grants, "grant": grant, "profile": profile, "skills": skills, "error": error,
        "read_enabled": read_enabled, "write_enabled": write_enabled, "tool_counts": counts, "memories": AssistantMemory.objects.filter(owner=request.user) if section == "memory" else [], **usage})
