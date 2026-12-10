from datetime import timedelta
import hashlib

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.core.exceptions import PermissionDenied
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from .mcp_access import issue_grant, revoke_grant, read_options, action_options, permission_rows, update_permissions
from .models import ExternalMCPGrant
from django.shortcuts import redirect, render
from django.utils import timezone

from .avatar import optimize_avatar, optimize_background
from .forms import AccountPasswordChangeForm, AvatarUploadForm, BackgroundUploadForm
from .models import Profile, ProfileBackground
from tenders.models import Counterparty, ProcessDefinition

@login_required
def index(request):
    return render(request, "core/index.html")


@sensitive_post_parameters("api_token")
@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def data(request):
    if not request.user.is_superuser or not request.user.is_active:
        raise PermissionDenied
    tab = request.GET.get("tab", "counterparties")
    if tab == "integrations":
        if request.method != "GET":
            return HttpResponse(status=405)
        from urllib.parse import urlencode
        query = {"section": "integrations"}
        if request.GET.get("integration"):
            query["integration"] = request.GET["integration"]
        return redirect("/assistant/settings/?" + urlencode(query))
    if request.method == "POST":
        return HttpResponse(status=405)
    return render(request, "core/data.html", {
        "tab": tab if tab in {"counterparties", "capabilities"} else "counterparties",
        "navigation_title": "Данные",
        "counterparties": Counterparty.objects.filter(is_active=True).prefetch_related("stage_links__stage").order_by("name"),
        "capabilities": ProcessDefinition.objects.filter(is_active=True).prefetch_related("counterparty_links").order_by("name"),
    })


def _integrations(request, sections):
    from mysite.external_mcp import _enabled, public_host, PATH
    from .external_agent_access import save_connection, remove_connection, adopt_connection, engine_key
    from .models import ExternalAgentConnection
    from tenders.models import OwnerFeedbackEvent
    from tenders.chat_usage import dialogue_usage
    token = error = new_grant_id = None
    opened = request.GET.get("integration", "")
    editing_permissions = False
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action in {"issue", "permissions", "api_save", "api_remove", "api_adopt"} and not request.is_secure():
                raise PermissionDenied
            if action == "issue":
                duration = request.POST.get("days", "0")
                token = issue_grant(request.user, request.POST.get("name", ""),
                    request.POST.getlist("tools"), None if duration == "unlimited" else int(duration),
                    api_url=request.POST.get("api_url", ""), api_token=request.POST.get("api_token", ""),
                    api_model=request.POST.get("api_model", ""), api_kind=request.POST.get("api_kind", "chat_completions"))
                new_grant_id = ExternalMCPGrant.objects.get(digest=hashlib.sha256(token.encode("ascii")).hexdigest()).pk
            elif action == "permissions":
                grant_id = int(request.POST.get("grant_id", "0"))
                opened = str(grant_id)
                editing_permissions = True
                update_permissions(request.user, grant_id, request.POST.getlist("tools"))
                return redirect(f"/assistant/settings/?section=integrations&integration={grant_id}#integration-{grant_id}")
            elif action == "api_save":
                save_connection(request.user, int(request.POST.get("grant_id", "0")),
                    request.POST.get("api_url", ""), request.POST.get("api_token", ""),
                    request.POST.get("api_model", ""), request.POST.get("api_kind", "chat_completions"))
                return redirect("/assistant/settings/?section=integrations")
            elif action == "api_remove":
                remove_connection(request.user, int(request.POST.get("grant_id", "0")))
                return redirect("/assistant/settings/?section=integrations")
            elif action == "api_adopt":
                adopt_connection(request.user, int(request.POST.get("grant_id", "0")), int(request.POST.get("connection_id", "0")))
                return redirect("/assistant/settings/?section=integrations")
            elif action == "revoke":
                revoke_grant(request.user, int(request.POST.get("grant_id", "0")))
                return redirect("/assistant/settings/?section=integrations")
            else:
                return HttpResponse(status=400)
        except ValueError as exc:
            error = str(exc)
    options = read_options(request.user)
    actions = action_options(request.user)
    labels = dict(options + actions)
    now = timezone.now()
    grants = list(ExternalMCPGrant.objects.filter(owner=request.user).select_related("agent_connection").order_by("-created_at"))
    pending = list(ExternalAgentConnection.objects.filter(owner=request.user, grant__isnull=True).order_by("pk"))
    for grant in grants:
        grant.active = grant.revoked_at is None and (grant.expires_at is None or grant.expires_at > now)
        grant.tool_labels = ", ".join(labels.get(t, t) for t in grant.tools)
        grant.expanded = str(grant.pk) == opened or grant.pk == new_grant_id
        grant.editing_permissions = editing_permissions and str(grant.pk) == opened
        grant.selected_tools = grant.tools
        grant.permission_rows = permission_rows(request.user, grant.tools)
        grant.tool_labels = "; ".join(row["label"] + ": " + ", ".join(("чтение" if cell["kind"] == "read" else "запись") + (" (частично)" if cell["partial"] else "") for cell in row["cells"] if cell["count"]) for row in grant.permission_rows if any(cell["count"] for cell in row["cells"]))
        grant.recent_calls = list(grant.calls.filter(created_at__gte=now - timedelta(days=1)).order_by("-pk")[:10])
        config = getattr(grant, "agent_connection", None)
        grant.api = config if config is not None and config.owner_id == request.user.pk else None
        receipts = OwnerFeedbackEvent.objects.filter(
            interaction__engine_key=engine_key(grant.pk), interaction__context__owner_id=request.user.pk,
            scope="assistant_conversation", payload__data__external_usage__isnull=False,
        ).order_by("-pk").values_list("payload", flat=True)[:100]
        grant.usage = dialogue_usage(list(receipts))
    response = render(request, "core/assistant_center.html", {
        "section": "integrations", "sections": sections, "navigation_title": "Настройки ассистента", "grants": grants,
        "read_options": options, "action_options": actions, "permission_rows": permission_rows(request.user), "mcp_enabled": _enabled(), "pending_connections": pending,
        "mcp_url": "https://" + public_host() + PATH, "new_token": token, "new_grant_id": new_grant_id, "integration_error": error, "editing_permissions": editing_permissions,
    })
    response["Referrer-Policy"] = "same-origin"
    return response


def _initials(user):
    letters = [part[:1].upper() for part in (user.first_name.strip(), user.last_name.strip()) if part]
    return "".join(letters) or "?"


@login_required
def account(request):
    profile, _ = Profile.objects.get_or_create(user=request.user)
    avatar_form = AvatarUploadForm()
    background_form = BackgroundUploadForm()
    password_form = AccountPasswordChangeForm(request.user)

    if request.method == "POST" and request.POST.get("action") == "avatar":
        avatar_form = AvatarUploadForm(request.POST, request.FILES)
        if avatar_form.is_valid():
            profile.avatar_data, profile.avatar_content_type = optimize_avatar(avatar_form.cleaned_data["avatar"])
            profile.avatar_updated_at = timezone.now()
            profile.save(update_fields=("avatar_data", "avatar_content_type", "avatar_updated_at"))
            messages.success(request, "Аватар обновлён.")
            return redirect("account")
    elif request.method == "POST" and request.POST.get("action") == "remove_avatar":
        profile.avatar_data = None
        profile.avatar_content_type = ""
        profile.avatar_updated_at = None
        profile.save(update_fields=("avatar_data", "avatar_content_type", "avatar_updated_at"))
        messages.success(request, "Аватар удалён.")
        return redirect("account")
    elif request.method == "POST" and request.POST.get("action") == "password":
        password_form = AccountPasswordChangeForm(request.user, request.POST)
        if password_form.is_valid():
            user = password_form.save()
            update_session_auth_hash(request, user)
            messages.success(request, "Пароль изменён.")
            return redirect("account")
    elif request.method == "POST" and request.POST.get("action") == "theme":
        choice = request.POST.get("theme", "")
        valid = {value for value, _ in Profile.THEME_CHOICES}
        if choice in valid:
            profile.theme = choice
            profile.save(update_fields=("theme",))
            messages.success(request, "Тема оформления сохранена.")
        return redirect("account")
    elif request.method == "POST" and request.POST.get("action") == "background":
        background_form = BackgroundUploadForm(request.POST, request.FILES)
        if background_form.is_valid():
            image_data, content_type = optimize_background(background_form.cleaned_data["background"])
            ProfileBackground.objects.update_or_create(
                profile=profile,
                defaults={"image_data": image_data, "content_type": content_type},
            )
            profile.background_updated_at = timezone.now()
            profile.save(update_fields=("background_updated_at",))
            messages.success(request, "Фон обновлён.")
            return redirect("account")
    elif request.method == "POST" and request.POST.get("action") == "remove_background":
        ProfileBackground.objects.filter(profile=profile).delete()
        profile.background_updated_at = None
        profile.save(update_fields=("background_updated_at",))
        messages.success(request, "Установлен общий фон.")
        return redirect("account")

    return render(request, "core/account.html", {
        "profile": profile,
        "initials": _initials(request.user),
        "avatar_form": avatar_form,
        "background_form": background_form,
        "password_form": password_form,
    })


@login_required
def avatar(request):
    return _avatar_response(Profile.objects.get_or_create(user=request.user)[0])


@login_required
def background(request):
    background_file = ProfileBackground.objects.filter(profile__user=request.user).first()
    if background_file is None:
        raise Http404
    response = HttpResponse(bytes(background_file.image_data), content_type=background_file.content_type or "image/webp")
    response["Cache-Control"] = "private, max-age=86400"
    return response


@login_required
def user_avatar(request, user_id):
    profile = Profile.objects.filter(user_id=user_id).first()
    return _avatar_response(profile)


def _avatar_response(profile):
    if profile is None or not profile.avatar_data:
        raise Http404
    response = HttpResponse(bytes(profile.avatar_data), content_type=profile.avatar_content_type or "image/webp")
    response["Cache-Control"] = "private, max-age=300"
    return response
