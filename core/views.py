from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.core.exceptions import PermissionDenied
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from .mcp_access import issue_grant, revoke_grant, read_options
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


@sensitive_post_parameters("timeweb_token")
@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def data(request):
    if not request.user.is_superuser or not request.user.is_active:
        raise PermissionDenied
    tab = request.GET.get("tab", "counterparties")
    if tab == "integrations":
        return _integrations(request)
    if request.method == "POST":
        return HttpResponse(status=405)
    return render(request, "core/data.html", {
        "tab": tab if tab in {"counterparties", "capabilities"} else "counterparties",
        "navigation_title": "Данные",
        "counterparties": Counterparty.objects.filter(is_active=True).prefetch_related("stage_links__stage").order_by("name"),
        "capabilities": ProcessDefinition.objects.filter(is_active=True).prefetch_related("counterparty_links").order_by("name"),
    })


def _integrations(request):
    from mysite.external_mcp import _enabled, HOST, PATH
    from .timeweb_access import save_connection, remove_connection, connection
    token = error = None
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "issue":
                duration = request.POST.get("days", "0")
                token = issue_grant(request.user, request.POST.get("name", ""),
                    request.POST.getlist("tools"), None if duration == "unlimited" else int(duration))
            elif action == "timeweb_save":
                if not request.is_secure():
                    raise PermissionDenied
                save_connection(request.user, request.POST.get("timeweb_url", ""), request.POST.get("timeweb_token", ""))
                return redirect("/data/?tab=integrations")
            elif action == "timeweb_remove":
                remove_connection(request.user)
                return redirect("/data/?tab=integrations")
            elif action == "revoke":
                revoke_grant(request.user, int(request.POST.get("grant_id", "0")))
                return redirect("/data/?tab=integrations")
            else:
                return HttpResponse(status=400)
        except ValueError as exc:
            error = str(exc)
    options = read_options(request.user)
    labels = dict(options)
    now = timezone.now()
    grants = list(ExternalMCPGrant.objects.filter(owner=request.user).order_by("-created_at"))
    for grant in grants:
        grant.active = grant.revoked_at is None and (grant.expires_at is None or grant.expires_at > now)
        grant.tool_labels = ", ".join(labels.get(t, t) for t in grant.tools)
        grant.recent_calls = list(grant.calls.filter(created_at__gte=now - timedelta(days=1)).order_by("-pk")[:10])
    timeweb = connection(request.user)
    response = render(request, "core/data.html", {
        "tab": "integrations", "navigation_title": "Данные", "grants": grants,
        "read_options": options, "mcp_enabled": _enabled(),
        "timeweb_url": timeweb.base_url if timeweb else "", "timeweb_connected": timeweb is not None,
        "mcp_url": "https://" + HOST + PATH, "new_token": token, "integration_error": error,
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
