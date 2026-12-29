from pathlib import Path
import uuid

from django.conf import settings
from django.contrib.auth.models import (
    AbstractBaseUser,
    BaseUserManager,
    PermissionsMixin,
)
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.signals import m2m_changed, post_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _


class AuditModel(models.Model):
    """
    Abstract base model providing full 4-column audit trail across all domain entities.
    Tracks user attribution and chronological timestamps.
    """

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(app_label)s_%(class)s_created",
        help_text=_("User who created this record"),
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(app_label)s_%(class)s_updated",
        help_text=_("User who last updated this record"),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class SluggedModel(models.Model):
    """Abstract mixin providing an auto-generated, unique URL slug."""

    slug = models.SlugField(max_length=255, unique=True, blank=True)
    RESERVED_SLUGS = frozenset()

    class Meta:
        abstract = True

    def get_slug_source(self):
        return getattr(self, "name", "") or ""

    def _build_unique_slug(self):
        base = (slugify(self.get_slug_source()) or "item")[:240].rstrip("-") or "item"
        if base in self.RESERVED_SLUGS:
            base = f"{base}-item"
        candidate = base
        counter = 2
        model_cls = type(self)
        while model_cls.objects.exclude(pk=self.pk).filter(slug=candidate).exists():
            candidate = f"{base}-{counter}"
            counter += 1
        return candidate

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = self._build_unique_slug()
        super().save(*args, **kwargs)

def find_case_insensitive_conflict(
    model_cls,
    field_name,
    value,
    exclude_pk=None,
    *,
    uppercase=False,
):
    """Normalize a string value and return (cleaned, exists_in_other_row)."""
    cleaned = (value or "").strip()
    if uppercase:
        cleaned = cleaned.upper()
    qs = model_cls.objects.filter(**{f"{field_name}__iexact": cleaned})
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    return cleaned, qs.exists()


class LegalEntity(AuditModel):
    """
    Represents registered corporate entities governing one or more operating countries.
    Supports both 1:1 (e.g. CANNA Deutschland GmbH -> DE) and 1:N
    (e.g. CANNA International NV -> NL, GB) associations via Country.legal_entity.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=50, unique=True, db_index=True)
    name = models.CharField(max_length=150)

    class Meta:
        db_table = "legal_entities"
        ordering = ["name"]
        verbose_name_plural = "Legal Entities"

    def clean(self):
        super().clean()
        errors = {}
        exclude_pk = None if self._state.adding else self.pk
        if self.code:
            code, exists = find_case_insensitive_conflict(
                LegalEntity,
                "code",
                self.code,
                exclude_pk=exclude_pk,
                uppercase=True,
            )
            self.code = code
            if exists:
                errors["code"] = _(
                    "A legal entity with code '%(code)s' already exists."
                ) % {"code": code}
        if self.name:
            name, exists = find_case_insensitive_conflict(
                LegalEntity,
                "name",
                self.name,
                exclude_pk=exclude_pk,
            )
            self.name = name
            if exists:
                errors["name"] = _(
                    "A legal entity with name '%(name)s' already exists."
                ) % {"name": name}
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.name} ({self.code})"


class Country(AuditModel):
    """
    Primary organizational and regulatory document segregation level.
    Each country is governed by a LegalEntity.
    """

    code = models.CharField(max_length=2, primary_key=True)
    name = models.CharField(max_length=100)
    legal_entity = models.ForeignKey(
        LegalEntity,
        on_delete=models.PROTECT,
        related_name="countries",
        help_text=_("Governing corporate legal entity"),
    )

    class Meta:
        db_table = "countries"
        ordering = ["name"]
        verbose_name_plural = "Countries"

    def clean(self):
        super().clean()
        errors = {}
        exclude_pk = None if self._state.adding else self.pk
        if self.code:
            code, exists = find_case_insensitive_conflict(
                Country,
                "code",
                self.code,
                exclude_pk=exclude_pk,
                uppercase=True,
            )
            if self._state.adding:
                self.code = code
            if exists:
                errors["code"] = _("Country code '%(code)s' already exists.") % {"code": code}
        if self.name:
            name, exists = find_case_insensitive_conflict(
                Country,
                "name",
                self.name,
                exclude_pk=exclude_pk,
            )
            self.name = name
            if exists:
                errors["name"] = _("A country with name '%(name)s' already exists.") % {"name": name}
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.name} ({self.code})"


class UserManager(BaseUserManager):
    """Custom manager for email-based User authentication."""

    def create_user(self, email, password=None, **extra_fields):
        """Create and save a User with the given email and password."""
        if not email:
            raise ValueError(_("The Email field must be set."))
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        """Create and save a SuperUser with active status and admin flags."""
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_active", True)
        extra_fields.setdefault("status", User.Status.ACTIVE)

        if extra_fields.get("is_staff") is not True:
            raise ValueError(_("Superuser must have is_staff=True."))
        if extra_fields.get("is_superuser") is not True:
            raise ValueError(_("Superuser must have is_superuser=True."))

        return self.create_user(email, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin, AuditModel):
    """
    Custom user model.
    """

    class Status(models.TextChoices):
        PENDING_APPROVAL = "pending_approval", _("Pending Approval")
        ACTIVE = "active", _("Active")
        INACTIVE = "inactive", _("Inactive")
        REJECTED = "rejected", _("Rejected")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(_("email address"), unique=True, db_index=True)
    company_name = models.CharField(max_length=255, blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING_APPROVAL,
        db_index=True,
    )
    legal_entities = models.ManyToManyField(
        LegalEntity,
        blank=True,
        editable=False,
        related_name="users",
        help_text=_("Auto-populated from the user's assigned countries"),
    )
    countries = models.ManyToManyField(
        Country,
        blank=True,
        related_name="users",
        help_text=_("Assigned operating countries the user can access"),
    )
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    phone = models.CharField(max_length=50, blank=True)
    is_staff = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    date_joined = models.DateTimeField(default=timezone.now)
    approved_by = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_users",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    rejected_by = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="rejected_users",
    )
    rejected_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        db_table = "users"
        ordering = ["-created_at"]
        permissions = [
            ("invite_user", "Can invite LP users"),
            ("approve_user", "Can approve or reject LP users"),
            ("view_all_entities", "Can view and switch across all legal entities"),
            ("view_activity_log", "Can view recent activity log"),
        ]

    def sync_legal_entities(self):
        """Sync legal_entities from the legal entities configured on assigned countries."""
        entity_ids = (
            self.countries.values_list("legal_entity_id", flat=True).distinct()
        )
        self.legal_entities.set(entity_ids)

    def get_full_name(self):
        return f"{self.first_name} {self.last_name}".strip()

    def get_short_name(self):
        return self.first_name or self.email

    def __str__(self):
        return self.email


class DocumentType(AuditModel):
    """Master classification for all regulatory and compliance document types."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=20, unique=True, db_index=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    has_batch_no = models.BooleanField(default=False)
    has_country = models.BooleanField(default=False)
    has_product = models.BooleanField(default=False)
    has_packaging = models.BooleanField(default=False)

    class Meta:
        db_table = "document_types"
        ordering = ["name"]

    def __str__(self):
        if f"({self.code.upper()})" in self.name.upper():
            return self.name
        return f"{self.name} ({self.code})"


class ProductCategory(AuditModel, SluggedModel):
    """Product classification categories scoped to operating Country records."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    countries = models.ManyToManyField(
        Country,
        related_name="categories",
    )
    code = models.CharField(max_length=50, unique=True, db_index=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    RESERVED_SLUGS = frozenset({"create"})

    class Meta:
        db_table = "product_categories"
        ordering = ["name"]
        verbose_name_plural = "Product Categories"

    def __str__(self):
        return f"{self.name} ({self.code})"

    def get_slug_source(self):
        return self.name or self.code


class ProductPackaging(AuditModel, SluggedModel):
    """Product packaging variants (e.g., Volume or Size) scoped to operating Country records."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    countries = models.ManyToManyField(
        Country,
        related_name="packagings",
    )
    code = models.CharField(max_length=50, unique=True, db_index=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    RESERVED_SLUGS = frozenset({"create"})

    class Meta:
        db_table = "product_packaging"
        ordering = ["name"]
        verbose_name_plural = "Product Packagings"

    def __str__(self):
        return f"{self.name} ({self.code})"

    def get_slug_source(self):
        return self.name or self.code


class Product(AuditModel, SluggedModel):
    """Master product catalog scoped to Country records with per-country publish visibility."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    countries = models.ManyToManyField(
        Country,
        through="ProductCountry",
        related_name="products",
    )
    category = models.ForeignKey(
        ProductCategory,
        on_delete=models.PROTECT,
        related_name="products",
    )
    packaging = models.ManyToManyField(
        ProductPackaging,
        blank=True,
        related_name="products",
    )
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    usage_instructions = models.TextField(blank=True)
    image = models.ImageField(upload_to="products/", null=True, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    RESERVED_SLUGS = frozenset({"create", "categories", "packaging", "availability"})

    class Meta:
        db_table = "products"
        ordering = ["name"]

    def __str__(self):
        return self.name

    def get_slug_source(self):
        return self.name


class ProductCountry(AuditModel):
    """Per-country mapping and publish visibility state for a Product."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="country_mappings",
    )
    country = models.ForeignKey(
        Country,
        on_delete=models.PROTECT,
        related_name="product_mappings",
    )
    is_published = models.BooleanField(default=True, db_index=True)

    class Meta:
        db_table = "product_countries"
        ordering = ["country__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["product", "country"],
                name="uniq_product_country",
            )
        ]

    def __str__(self):
        state = "Published" if self.is_published else "Unpublished"
        return f"{self.product.name} — {self.country.code} ({state})"


class Document(AuditModel, SluggedModel):
    """
    Document master.
    """

    class Status(models.TextChoices):
        PUBLISHED = "published", _("Published")
        UNPUBLISHED = "unpublished", _("Not Published")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="documents",
    )
    package = models.ForeignKey(
        ProductPackaging,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="documents",
    )
    country = models.ForeignKey(
        Country,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="documents",
    )
    doc_type = models.ForeignKey(
        DocumentType,
        to_field="code",
        on_delete=models.PROTECT,
        related_name="documents",
    )
    batch_number = models.CharField(max_length=100, blank=True, db_index=True)
    title = models.CharField(max_length=255)
    file = models.FileField(upload_to="documents/")
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.UNPUBLISHED,
        db_index=True,
    )
    published_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_documents",
    )
    RESERVED_SLUGS = frozenset({"upload", "types", "download-zip"})

    class Meta:
        db_table = "documents"
        ordering = ["-created_at"]
        permissions = [
            ("publish_document", "Can publish or unpublish documents"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["product", "country", "doc_type"],
                condition=models.Q(status="published"),
                name="uniq_published_document_per_product_country_type",
            )
        ]

    def __str__(self):
        return self.title

    @property
    def filename(self):
        """Return the base PDF filename without storage directory prefix."""
        if not self.file or not self.file.name:
            return ""
        return Path(self.file.name).name

    def get_slug_source(self):
        parts = [self.title]
        if self.country_id:
            parts.append(self.country_id)
        if self.doc_type_id:
            parts.append(self.doc_type_id)
        return " ".join(parts)


class Batch(AuditModel):
    """Finished production lots and attached Quality Control Certificates (QCC)."""

    class Status(models.TextChoices):
        RELEASED = "released", _("Released")
        QUARANTINE = "quarantine", _("Quarantine")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="batches",
    )
    doc_type = models.ForeignKey(
        DocumentType,
        to_field="code",
        on_delete=models.PROTECT,
        related_name="batches",
    )
    batch_number = models.CharField(max_length=100, unique=True, db_index=True)
    production_date = models.DateField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    certificate = models.FileField(upload_to="certificates/", null=True, blank=True)
    status = models.CharField(
        max_length=50,
        choices=Status.choices,
        default=Status.RELEASED,
        db_index=True,
    )

    class Meta:
        db_table = "batches"
        ordering = ["-created_at"]
        verbose_name_plural = "Batches"

    def __str__(self):
        return self.batch_number


class BatchUploadQueue(AuditModel):
    """Automated ingestion queue for batch certificate PDFs."""

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        PARSED = "parsed", _("Parsed")
        PROCESSED = "processed", _("Processed")
        FAILED = "failed", _("Failed")
        ERROR = "error", _("Error")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    filename = models.CharField(max_length=255)
    file = models.FileField(upload_to="queue/")
    file_hash = models.CharField(max_length=64, blank=True, db_index=True)
    status = models.CharField(
        max_length=30,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    extracted_batch_number = models.CharField(max_length=100, blank=True)
    matched_product = models.ForeignKey(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="batch_upload_queue_items",
    )
    doc_type = models.ForeignKey(
        DocumentType,
        to_field="code",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="batch_upload_queue_items",
    )
    matched_batch = models.ForeignKey(
        Batch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="upload_queue_items",
    )
    failure_reason = models.TextField(blank=True)

    class Meta:
        db_table = "batch_upload_queue"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.filename} ({self.status})"


class OutgoingMailConfig(AuditModel):
    """SMTP configuration for outbound portal emails."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    host = models.CharField(max_length=50)
    port = models.IntegerField()
    name = models.CharField(max_length=50)
    username = models.CharField(max_length=50)
    password = models.CharField(max_length=255)
    is_active = models.BooleanField(default=False)

    class Meta:
        db_table = "outgoing_mail_configurations"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.host}:{self.port})"


class IncomingMailConfig(AuditModel):
    """IMAP configuration for inbound QCC document fetching."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    url = models.CharField(max_length=255)
    name = models.CharField(max_length=50)
    username = models.CharField(max_length=50)
    is_active = models.BooleanField(default=False)

    class Meta:
        db_table = "incoming_mail_configurations"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.username})"


class PortalSettings(AuditModel):
    """Singleton portal-wide configuration linking workflow roles to auth Groups."""

    SINGLETON_PK = 1

    id = models.PositiveSmallIntegerField(
        primary_key=True,
        default=SINGLETON_PK,
        editable=False,
    )
    default_customer_group = models.ForeignKey(
        "auth.Group",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="default_customer_portal_settings",
        help_text=_("Default role group used for customer accounts and single-country rules."),
    )
    weekly_qcc_mail_groups = models.ManyToManyField(
        "auth.Group",
        blank=True,
        related_name="weekly_qcc_mail_portal_settings",
        help_text=_("Role groups configured to receive weekly QCC document summary emails."),
    )
    weekly_other_doc_mail_groups = models.ManyToManyField(
        "auth.Group",
        blank=True,
        related_name="weekly_other_doc_mail_portal_settings",
        help_text=_("Role groups configured to receive weekly non-QCC document summary emails."),
    )

    class Meta:
        db_table = "portal_settings"
        verbose_name = "General Settings"
        verbose_name_plural = "General Settings"

    def save(self, *args, **kwargs):
        self.pk = self.SINGLETON_PK
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls):
        """Return the singleton PortalSettings row, creating it if absent."""
        obj, _ = cls.objects.get_or_create(pk=cls.SINGLETON_PK)
        return obj

    @classmethod
    def referencing_labels_for_group(cls, group):
        """Return human-readable General Settings labels currently using this Group."""
        if group is None:
            return []
        cfg = cls.objects.filter(pk=cls.SINGLETON_PK).first()
        if cfg is None:
            return []
        labels = []
        if cfg.default_customer_group_id == group.pk:
            labels.append("Default LP User Role")
        if cfg.weekly_qcc_mail_groups.filter(pk=group.pk).exists():
            labels.append("Weekly QCC Mail Group")
        if cfg.weekly_other_doc_mail_groups.filter(pk=group.pk).exists():
            labels.append("Weekly Other Document Mail Group")
        return labels

    def __str__(self):
        return "Portal General Settings"


class ActivityEvent(models.Model):
    """Immutable audit log entries for document actions, portal settings, email config, and scheduled jobs."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="activity_events",
    )
    action = models.CharField(max_length=64, db_index=True)
    details = models.TextField()
    document_id = models.UUIDField(null=True, blank=True, db_index=True)
    countries = models.ManyToManyField(
        Country,
        blank=True,
        related_name="activity_events",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "activity_events"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.action}: {self.details[:60]}"


@receiver(m2m_changed, sender=User.countries.through)
def sync_user_legal_entities_on_country_change(
    sender, instance, action, reverse, **kwargs
):
    """Automatically sync User.legal_entities whenever User.countries changes."""
    if action not in ("post_add", "post_remove", "post_clear"):
        return
    if reverse:
        pk_set = kwargs.get("pk_set") or set()
        for user in User.objects.filter(pk__in=pk_set):
            user.sync_legal_entities()
    else:
        instance.sync_legal_entities()


@receiver(post_save, sender=Country)
def sync_users_legal_entities_on_country_save(sender, instance, created, **kwargs):
    """Re-sync affected users' legal_entities if a Country's legal_entity changes."""
    if created:
        return
    for user in instance.users.all():
        user.sync_legal_entities()
