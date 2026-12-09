"""Owner-managed API extension of an existing MCP integration."""
import base64
import ipaddress
import re
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from .models import ExternalAgentConnection, ExternalMCPGrant

ENGINE_PREFIX = "external:"
API_KIND = "chat_completions"


def enabled():
    from mysite.external_mcp import _enabled
    return _enabled()


def engine_id(key):
    if isinstance(key, str) and re.fullmatch(r"external:[1-9][0-9]{0,18}", key):
        value = int(key[len(ENGINE_PREFIX):])
        if value <= 9223372036854775807:
            return value
    return None


def engine_key(grant_id):
    return ENGINE_PREFIX + str(grant_id)


def _cipher(owner_id):
    # Retain the original key derivation for existing encrypted credentials.
    key = salted_hmac("psadmin.timeweb.credentials.v1", str(owner_id), algorithm="sha256").digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _owner(user):
    return bool(user and user.is_active and user.is_superuser and user.pk)


def public_ip(value):
    try:
        addr = ipaddress.ip_address(value)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        return addr.is_global and not (addr.is_multicast or addr.is_reserved or addr.is_loopback or addr.is_link_local)
    except ValueError:
        return False


def normalize_url(value):
    value = value.strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if (len(value) > 2048 or not value.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in value)
                or parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443)
                or parsed.query or parsed.fragment or "\\" in value or "%" in parsed.netloc
                or not re.fullmatch(r"[a-zA-Z0-9.-]+", host) or "." not in host
                or host.endswith((".local", ".localhost", ".internal", ".test")) or host.endswith(".")):
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not public_ip(host):
                raise ValueError
        if not parsed.path or parsed.path == "/":
            raise ValueError
    except ValueError:
        raise ValueError("Укажите публичный HTTPS URL API агента без логина, параметров и нестандартного порта.") from None
    return value


def completion_url(base_url):
    base = normalize_url(base_url)
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


def _active_grants(user=None):
    qs = ExternalMCPGrant.objects.filter(owner__is_active=True, owner__is_superuser=True,
        revoked_at__isnull=True).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
    return qs.filter(owner=user) if user is not None else qs


def available_modes(user=None):
    if not enabled() or (user is not None and not _owner(user)):
        return {}
    return {engine_key(pk): name for pk, name in _active_grants(user).filter(
        agent_connection__api_kind=API_KIND,
        agent_connection__owner_id=F("owner_id")).order_by("pk").values_list("pk", "name")}


def _locked_grant(user, grant_id):
    if not _owner(user) or not enabled():
        raise PermissionDenied
    grant = _active_grants(user).select_for_update().filter(pk=grant_id).first()
    if grant is None:
        raise PermissionDenied
    return grant


@transaction.atomic
@sensitive_variables("token", "encrypted")
def save_connection(user, grant_id, base_url, token, api_model="", api_kind=API_KIND):
    grant = _locked_grant(user, grant_id)
    if api_kind != API_KIND:
        raise ValueError("Этот формат API пока не поддерживается.")
    base_url = normalize_url(base_url)
    token = token.strip()
    api_model = api_model.strip()
    if len(api_model) > 200 or any(ord(c) < 32 for c in api_model):
        raise ValueError("Некорректное имя модели API.")
    current = ExternalAgentConnection.objects.filter(grant=grant, owner=user).first()
    if token:
        if not 1 <= len(token) <= 2048 or not token.isascii() or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
            raise ValueError("Укажите API-токен без префикса Bearer.")
        encrypted = _cipher(user.pk).encrypt(token.encode("ascii"))
    elif current and current.base_url == base_url:
        encrypted = current.encrypted_token
    else:
        raise ValueError("Введите API-токен для нового адреса.")
    ExternalAgentConnection.objects.update_or_create(grant=grant, defaults={
        "owner": user, "base_url": base_url, "encrypted_token": encrypted,
        "api_model": api_model, "api_kind": api_kind,
    })


@transaction.atomic
def remove_connection(user, grant_id):
    grant = _locked_grant(user, grant_id)
    ExternalAgentConnection.objects.filter(grant=grant, owner=user).delete()


@transaction.atomic
def adopt_connection(user, grant_id, connection_id):
    grant = _locked_grant(user, grant_id)
    if ExternalAgentConnection.objects.filter(grant=grant).exists():
        raise ValueError("В этой интеграции уже настроен API.")
    pending = ExternalAgentConnection.objects.select_for_update().filter(
        pk=connection_id, owner=user, grant__isnull=True).first()
    if pending is None:
        raise PermissionDenied
    normalize_url(pending.base_url)
    pending.grant = grant
    pending.save(update_fields=["grant", "updated_at"])


@sensitive_variables("token")
def configuration(user, key):
    grant_id = engine_id(key)
    if grant_id is None or not _owner(user) or not enabled():
        return None
    item = ExternalAgentConnection.objects.filter(owner=user, grant_id=grant_id,
        grant__in=_active_grants(user), api_kind=API_KIND).first()
    if item is None:
        return None
    try:
        token = _cipher(user.pk).decrypt(bytes(item.encrypted_token)).decode("ascii")
        return completion_url(item.base_url), token, item.api_model
    except (InvalidToken, UnicodeError, ValueError):
        return None
