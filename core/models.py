from django.conf import settings
from django.db import models


class Profile(models.Model):
    ROLE_MANAGER = "manager"
    ROLE_OWNER = "owner"

    ROLE_CHOICES = [
        (ROLE_MANAGER, "Manager"),
        (ROLE_OWNER, "Owner"),
    ]

    THEME_AUTO = ""
    THEME_LIGHT = "light"
    THEME_DARK = "dark"

    THEME_CHOICES = [
        (THEME_AUTO, "Как в системе"),
        (THEME_LIGHT, "Светлая"),
        (THEME_DARK, "Тёмная"),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    role = models.CharField(
        max_length=20,
        choices=ROLE_CHOICES,
        default=ROLE_MANAGER,
    )
    theme = models.CharField(
        "Тема оформления",
        max_length=10,
        choices=THEME_CHOICES,
        default=THEME_AUTO,
        blank=True,
    )
    avatar_data = models.BinaryField("Аватар", null=True, blank=True, editable=False)
    avatar_content_type = models.CharField(max_length=40, blank=True, editable=False)
    avatar_updated_at = models.DateTimeField(null=True, blank=True, editable=False)
    background_updated_at = models.DateTimeField(null=True, blank=True, editable=False)

    @property
    def has_avatar(self):
        return bool(self.avatar_data)

    @property
    def has_background(self):
        return self.background_updated_at is not None

    def __str__(self):
        return f"{self.user.username} ({self.role})"


class ProfileBackground(models.Model):
    profile = models.OneToOneField(Profile, on_delete=models.CASCADE, related_name="background_file")
    image_data = models.BinaryField("Фон", editable=False)
    content_type = models.CharField(max_length=40, default="image/webp", editable=False)

    class Meta:
        verbose_name = "Фон пользователя"
        verbose_name_plural = "Фоны пользователей"


class ExternalMCPGrant(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    name = models.CharField("Интеграция", max_length=120)
    digest = models.CharField(max_length=64, unique=True, editable=False)
    tools = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)


class ExternalAgentConnection(models.Model):
    # A null grant is an unassigned historical configuration, never executable.
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    grant = models.OneToOneField(ExternalMCPGrant, on_delete=models.PROTECT,
                                related_name="agent_connection", null=True, blank=True)
    base_url = models.URLField("URL агента", max_length=2048)
    api_kind = models.CharField(max_length=32, default="chat_completions")
    api_model = models.CharField("Модель API", max_length=200, blank=True, default="")
    encrypted_token = models.BinaryField(editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class ExternalMCPCall(models.Model):
    grant = models.ForeignKey(ExternalMCPGrant, on_delete=models.CASCADE, related_name="calls")
    # Only set after verifying a host-generated active turn reference and the grant.
    conversation_id = models.PositiveBigIntegerField(null=True, blank=True, db_index=True)
    tool = models.CharField(max_length=120)
    arguments = models.TextField()
    result = models.TextField()
    status = models.PositiveSmallIntegerField()
    duration_ms = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class AssistantProfile(models.Model):
    """Owner's settings for one existing integration; never stores its chat/MCP keys."""
    grant = models.OneToOneField(ExternalMCPGrant, on_delete=models.PROTECT,
                                 related_name="assistant_profile")
    instructions = models.TextField(blank=True, default="")
    proactivity = models.CharField(max_length=20, default="off", choices=[
        ("off", "Выключена"), ("important", "Важные новые знания"),
        ("corrections", "Только явные исправления")])
    read_enabled = models.BooleanField(default=True)
    write_enabled = models.BooleanField(default=True)
    management_token = models.BinaryField(default=bytes, editable=False)
    management_agent_id = models.CharField(max_length=80, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)


class AssistantSkill(models.Model):
    profile = models.ForeignKey(AssistantProfile, on_delete=models.PROTECT, related_name="skills")
    name = models.CharField(max_length=100)
    when_to_use = models.TextField()
    instruction = models.TextField()
    revision = models.PositiveIntegerField(default=1)
    history = models.JSONField(default=list)
    remote_id = models.CharField(max_length=80, blank=True, default="")
    remote_version = models.PositiveIntegerField(null=True, blank=True)
    published_revision = models.PositiveIntegerField(default=0)
    remote_enabled = models.BooleanField(default=False)
    sync_uncertain = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)


class AssistantMemory(models.Model):
    """Explicitly saved, owner-private facts independent of provider and model."""
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="assistant_memories")
    text = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["pk"]
        constraints = [models.UniqueConstraint(fields=["owner", "text"], name="assistant_memory_owner_text_unique")]
