"""Administrator-only TEST credentials for the managed Timeweb agent."""
import base64
import re

from cryptography.fernet import Fernet, InvalidToken
from django.core.exceptions import PermissionDenied
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from .models import TimewebAgentConnection

BASE_PATTERN = re.compile(
    r"https://agent\.timeweb\.cloud/api/v1/cloud-ai/agents/"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/v1"
)


def enabled():
    from mysite.external_mcp import _enabled
    return _enabled()


def _cipher(owner_id):
    # Separate, owner-bound encryption key derived from protected Django SECRET_KEY.
    key = salted_hmac("psadmin.timeweb.credentials.v1", str(owner_id), algorithm="sha256").digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _owner(user):
    return bool(user and user.is_active and user.is_superuser and user.pk)


@sensitive_variables("token")
def save_connection(user, base_url, token):
    if not _owner(user) or not enabled():
        raise PermissionDenied
    base_url = base_url.strip().rstrip("/")
    token = token.strip()
    if not BASE_PATTERN.fullmatch(base_url):
        raise ValueError("Укажите OpenAI URL агента Timeweb.")
    if not 16 <= len(token) <= 2048 or not token.isascii() or any(c.isspace() or ord(c) < 33 for c in token):
        raise ValueError("Укажите API-токен агента без префикса Bearer.")
    TimewebAgentConnection.objects.update_or_create(owner=user, defaults={
        "base_url": base_url, "encrypted_token": _cipher(user.pk).encrypt(token.encode("ascii")),
    })


def remove_connection(user):
    if not _owner(user) or not enabled():
        raise PermissionDenied
    TimewebAgentConnection.objects.filter(owner=user).delete()


def connection(user):
    if not _owner(user) or not enabled():
        return None
    return TimewebAgentConnection.objects.filter(owner=user).first()


def available(user=None):
    if not enabled():
        return False
    if user is None:
        return TimewebAgentConnection.objects.filter(owner__is_active=True, owner__is_superuser=True).exists()
    return connection(user) is not None


@sensitive_variables("token")
def configuration(user):
    item = connection(user)
    if item is None or not BASE_PATTERN.fullmatch(item.base_url):
        return None
    try:
        token = _cipher(user.pk).decrypt(bytes(item.encrypted_token)).decode("ascii")
    except (InvalidToken, UnicodeError, ValueError):
        return None
    return item.base_url + "/chat/completions", token
