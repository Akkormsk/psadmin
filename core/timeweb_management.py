"""Native Timeweb Skills management using the verified existing API credential or optional separate key."""
import json
import re
from urllib.parse import urlsplit

from django.views.decorators.debug import sensitive_variables
from cryptography.fernet import InvalidToken
from .external_agent_access import _cipher

HOST = "api.timeweb.cloud"
ROOT = "/api/v1/cloud-ai"
ID = re.compile(r"[A-Za-z0-9-]{1,80}")


class ManagementError(ValueError):
    pass


class UncertainManagementError(ManagementError):
    pass


def agent_id(base_url):
    target = urlsplit(base_url)
    match = re.fullmatch(r"/api/v1/cloud-ai/agents/([A-Za-z0-9-]{1,80})/v1(?:/chat/completions)?/?", target.path)
    if target.scheme != "https" or target.hostname != "agent.timeweb.cloud" or not match:
        raise ManagementError("Нативные навыки доступны для подтверждённого URL агента Timeweb.")
    return match.group(1)


def identifier(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool) or not ID.fullmatch(str(value)):
        raise UncertainManagementError("Timeweb вернул неподтверждённый идентификатор.")
    return str(value)


def version(value):
    if type(value) is not int or value < 1 or value > 2147483647:
        raise UncertainManagementError("Timeweb вернул неподтверждённую версию.")
    return value


def management_cipher(owner_id):
    return _cipher("assistant-management:" + str(owner_id))


@sensitive_variables("token", "headers")
def api(token, method, path, payload=None):
    from tenders.external_agent_chat import PinnedHTTPSConnection, public_addresses
    conn = None
    try:
        conn = PinnedHTTPSConnection(HOST, public_addresses(HOST))
        conn.timeout = 15
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        conn.request(method, ROOT + path, body=None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers)
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            error = UncertainManagementError if response.status >= 500 or response.status == 408 else ManagementError
            raise error(f"Timeweb API: HTTP {response.status}. Автоматического повтора нет.")
        raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise UncertainManagementError("Ответ Timeweb слишком большой.")
        value = json.loads(raw) if raw else {}
        if not isinstance(value, dict):
            raise UncertainManagementError("Неизвестный формат ответа Timeweb.")
        return value
    except ManagementError:
        raise
    except Exception:
        raise UncertainManagementError("Ответ Timeweb не подтверждён. Автоматического повтора нет.") from None
    finally:
        if conn is not None:
            conn.close()


@sensitive_variables("token")
def existing_token(profile, base_url):
    from .external_agent_access import configuration, completion_url
    # Use the chat credential only for the exact, verified Timeweb endpoint.
    agent_id(base_url)
    config = configuration(profile.grant.owner, "external:" + str(profile.grant_id))
    if not config or config[0] != completion_url(base_url):
        raise ManagementError("Сохранённый API-ключ агента недоступен.")
    return config[1]


@sensitive_variables("token")
def verify_agent(token, access_id, numeric_id):
    if not re.fullmatch(r"[1-9][0-9]{0,19}", numeric_id):
        raise ManagementError("Неверный ID управления Timeweb.")
    actual = api(token, "GET", "/agents/" + numeric_id).get("agent")
    if not isinstance(actual, dict) or str(actual.get("id")) != numeric_id or str(actual.get("access_id")) != access_id:
        raise ManagementError("Идентификатор управления не соответствует выбранному агенту.")
    return numeric_id


@sensitive_variables("token")
def resolve_agent(token, access_id):
    agents = api(token, "GET", "/agents").get("agents")
    matches = [a for a in agents if isinstance(a, dict) and str(a.get("access_id")) == access_id] if isinstance(agents, list) else []
    if len(matches) != 1:
        raise ManagementError("Не удалось однозначно найти агента Timeweb по идентификатору доступа.")
    rid = matches[0].get("id")
    if type(rid) is not int or rid <= 0:
        raise ManagementError("Timeweb не вернул числовой ID управления.")
    return verify_agent(token, access_id, str(rid))


@sensitive_variables("token")
def save_management(profile, base_url, token=""):
    access_id = agent_id(base_url)
    token = token.strip()
    separate = bool(token)
    if separate and (len(token) > 4096 or not token.isascii() or any(ord(c) <= 32 or ord(c) >= 127 for c in token)):
        raise ManagementError("Введите ключ Timeweb Cloud без Bearer.")
    if not separate:
        token = existing_token(profile, base_url)
    aid = resolve_agent(token, access_id)
    if profile.management_agent_id and profile.management_agent_id not in {aid, access_id}:
        raise ManagementError("Агент изменился. Создайте отдельную интеграцию для другого агента.")
    linked = api(token, "GET", "/agents/" + aid + "/skills").get("agent_skills")
    if not isinstance(linked, list):
        raise ManagementError("Не удалось подтвердить доступ к навыкам.")
    profile.management_token = management_cipher(profile.grant.owner_id).encrypt(token.encode("ascii")) if separate else b""
    profile.management_agent_id = aid
    profile.save(update_fields=["management_token", "management_agent_id", "updated_at"])


@sensitive_variables("token")
def publish(profile, skill, base_url, *, disable=False):
    access_id = agent_id(base_url)
    if skill.profile_id != profile.pk:
        raise ManagementError("Навык относится к другой интеграции.")
    if not profile.management_agent_id:
        raise ManagementError("Сначала проверьте доступ к нативным навыкам Timeweb.")
    if skill.sync_uncertain:
        raise ManagementError("Предыдущая операция не подтверждена. Сверьте навык в Timeweb; повтор заблокирован.")
    try:
        token = management_cipher(profile.grant.owner_id).decrypt(bytes(profile.management_token)).decode("ascii") if profile.management_token else existing_token(profile, base_url)
    except (InvalidToken, UnicodeError):
        raise ManagementError("Ключ управления недоступен.") from None
    # Identity is checked on every mutation, including after a credential or URL change.
    aid = verify_agent(token, access_id, profile.management_agent_id)
    agent_path = "/agents/" + aid + "/skills"
    payload = {"name": skill.name, "when_to_use": skill.when_to_use, "instruction": skill.instruction}
    # Never adopt a pre-existing skill by name or overwrite changes made elsewhere.
    try:
        if skill.remote_id:
            rid = identifier(skill.remote_id)
            if disable:
                api(token, "PUT", agent_path + "/" + rid, {"is_enabled": False})
            else:
                remote = api(token, "GET", "/skills/" + rid).get("skill")
                if not isinstance(remote, dict) or identifier(remote.get("id")) != rid:
                    raise ManagementError("Не удалось сверить существующий навык.")
                if version(remote.get("current_version")) != skill.remote_version:
                    raise ManagementError("Навык изменён в Timeweb. Публикация остановлена, чтобы не затереть изменения.")
                count = remote.get("agents_count")
                if type(count) is not int or count < 0:
                    raise ManagementError("Не удалось проверить, у каких агентов используется навык.")
                if count:
                    linked_before = api(token, "GET", agent_path).get("agent_skills")
                    own = next((x for x in linked_before if isinstance(x, dict) and str(x.get("skill_id")) == rid and x.get("is_enabled") is True), None) if isinstance(linked_before, list) else None
                    if count > 1 or own is None:
                        raise ManagementError("Навык используется другим агентом. Общие навыки не изменяем.")
                if any(remote.get(k) != v for k, v in payload.items()):
                    updated = api(token, "PATCH", "/skills/" + rid, payload).get("skill")
                    if not isinstance(updated, dict) or identifier(updated.get("id")) != rid:
                        raise UncertainManagementError("Изменение навыка не подтверждено.")
                    skill.remote_version = version(updated.get("current_version"))
                    skill.save(update_fields=["remote_version", "updated_at"])
                api(token, "POST", agent_path + "/connect", {"skill_ids": [int(rid) if rid.isdigit() else rid]})
        else:
            if disable:
                raise ManagementError("Навык ещё не опубликован.")
            created = api(token, "POST", "/skills", payload).get("skill")
            if not isinstance(created, dict):
                raise UncertainManagementError("Создание навыка не подтверждено.")
            rid = identifier(created.get("id"))
            skill.remote_id = rid
            skill.remote_version = version(created.get("current_version"))
            skill.save(update_fields=["remote_id", "remote_version", "updated_at"])
            api(token, "POST", agent_path + "/connect", {"skill_ids": [int(rid) if rid.isdigit() else rid]})
        linked = api(token, "GET", agent_path).get("agent_skills")
        match = next((x for x in linked if isinstance(x, dict) and str(x.get("skill_id")) == rid), None) if isinstance(linked, list) else None
        if not match or match.get("is_connected") is not True or match.get("is_enabled") is not (not disable) or (not disable and match.get("pinned_version") != skill.remote_version):
            raise UncertainManagementError("Состояние подключения навыка не подтверждено.")
        skill.remote_enabled = not disable
        if not disable:
            skill.published_revision = skill.revision
        skill.save(update_fields=["remote_enabled", "published_revision", "updated_at"])
    except UncertainManagementError:
        skill.sync_uncertain = True
        skill.save(update_fields=["sync_uncertain", "updated_at"])
        raise
