import uuid
from django.db import models
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.utils.translation import gettext_lazy as _


class UserManager(BaseUserManager):
    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError(_("An email address must be provided."))
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        extra_fields.setdefault('role', User.Role.GLOBAL_ADMIN)
        extra_fields.setdefault('status', User.AccountStatus.ACTIVE)

        if extra_fields.get('is_staff') is not True:
            raise ValueError(_("Superuser must have is_staff=True."))
        if extra_fields.get('is_superuser') is not True:
            raise ValueError(_("Superuser must have is_superuser=True."))

        return self.create_user(email, password, **extra_fields)


class LegalEntity(models.Model):
    """
    Represents legal entities (e.g., CANNA Canada Corp., CANNA Deutschland GmbH, CANNA International NV).
    Supports 1:1 and 1:N relationships with countries.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=50, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "legal_entities"
        ordering = ["name"]
        verbose_name_plural = "Legal Entities"

    def __str__(self):
        return f"{self.name} ({self.code})"


class BusinessUnit(models.Model):
    """Retained for backward compatibility and organizational grouping."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=20, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "business_units"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.code})"


class Language(models.Model):
    code = models.CharField(max_length=5, primary_key=True)
    name = models.CharField(max_length=50)

    class Meta:
        db_table = "languages"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.code})"


class Country(models.Model):
    """
    Country is the primary level of data segregation.
    Each country is associated with a LegalEntity (1:1 or 1:N).
    """
    code = models.CharField(max_length=2, primary_key=True)
    name = models.CharField(max_length=100)
    default_language = models.ForeignKey(
        Language,
        on_delete=models.PROTECT,
        related_name="countries"
    )
    legal_entity = models.ForeignKey(
        LegalEntity,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="countries"
    )

    class Meta:
        db_table = "countries"
        ordering = ["name"]
        verbose_name_plural = "Countries"

    def __str__(self):
        return f"{self.name} ({self.code})"


class ProductCategory(models.Model):
    """Product Category for menu discovery and grouped filtering (e.g. Nutrients, Substrates)."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=50, unique=True)
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "product_categories"
        ordering = ["name"]
        verbose_name_plural = "Product Categories"

    def __str__(self):
        return self.name


class User(AbstractUser):
    class Role(models.TextChoices):
        LP_USER = "lp_user", _("LP Customer / Partner")
        ENTITY_ADMIN = "bu_admin", _("Entity Administrator")
        GLOBAL_ADMIN = "super_admin", _("Global Administrator")

    # Backward compatibility alias
    BU_ADMIN = "bu_admin"
    SUPER_ADMIN = "super_admin"

    class AccountStatus(models.TextChoices):
        PENDING_APPROVAL = "pending_approval", _("Pending Approval")
        ACTIVE = "active", _("Active")
        DEACTIVATED = "deactivated", _("Deactivated")
        REJECTED = "rejected", _("Rejected")

    username = None
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(_("email address"), unique=True)
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.LP_USER)
    status = models.CharField(max_length=20, choices=AccountStatus.choices, default=AccountStatus.PENDING_APPROVAL)
    country = models.ForeignKey(
        Country,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users"
    )
    legal_entity = models.ForeignKey(
        LegalEntity,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users"
    )
    business_unit = models.ForeignKey(
        BusinessUnit,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="members"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    objects = UserManager()

    class Meta:
        db_table = "users"

    @property
    def is_global_admin(self):
        return self.role == self.Role.GLOBAL_ADMIN or self.is_superuser

    @property
    def is_entity_admin(self):
        return self.role in [self.Role.ENTITY_ADMIN, self.Role.GLOBAL_ADMIN] or self.is_staff

    @property
    def is_lp_user(self):
        return self.role == self.Role.LP_USER

    @property
    def user_country(self):
        if self.country:
            return self.country
        if hasattr(self, "lp_profile") and self.lp_profile.country:
            return self.lp_profile.country
        return None

    @property
    def user_entity(self):
        if self.legal_entity:
            return self.legal_entity
        country = self.user_country
        if country and country.legal_entity:
            return country.legal_entity
        return None


class LPProfile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="lp_profile")
    company_name = models.CharField(max_length=255)
    country = models.ForeignKey(Country, on_delete=models.PROTECT, related_name="lp_profiles")
    phone = models.CharField(max_length=50, blank=True)
    approved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_profiles"
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default="")

    class Meta:
        db_table = "lp_profiles"

    def __str__(self):
        return f"{self.company_name} ({self.country.code})"


class Product(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product_code = models.CharField(max_length=50, unique=True, db_index=True)
    name = models.CharField(max_length=255)
    category = models.ForeignKey(
        ProductCategory,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="products"
    )
    short_description = models.CharField(max_length=300, blank=True, default="")
    description = models.TextField(blank=True, default="")
    usage_instructions = models.TextField(blank=True, default="")
    image = models.ImageField(upload_to="products/", null=True, blank=True)
    countries = models.ManyToManyField(
        Country,
        related_name="products",
        blank=True
    )
    is_active = models.BooleanField(default=True)
    external_erp_id = models.CharField(max_length=100, blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "products"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} [{self.product_code}]"


class Document(models.Model):
    class DocumentType(models.TextChoices):
        SDS = "SDS", _("Safety Data Sheet")
        TDS = "TDS", _("Technical Data Sheet / PDS")
        DOC = "DOC", _("Declaration of Conformity")
        LABEL = "LABEL", _("Product Label")
        REG_CERT = "REG_CERT", _("Registration Certificate")
        COA = "COA", _("Certificate of Analysis")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="documents")
    doc_type = models.CharField(max_length=10, choices=DocumentType.choices, db_index=True)
    title = models.CharField(max_length=255)
    country = models.ForeignKey(Country, on_delete=models.PROTECT, related_name="documents")
    language = models.ForeignKey(Language, on_delete=models.PROTECT, related_name="documents")
    file = models.FileField(upload_to="documents/", max_length=500)
    version = models.CharField(max_length=20, default="1.0")
    effective_date = models.DateField(null=True, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "documents"
        ordering = ["-uploaded_at"]

    def __str__(self):
        return f"{self.title} ({self.doc_type}) - {self.country.code}"


class Batch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="batches")
    batch_number = models.CharField(max_length=100, unique=True, db_index=True)
    production_date = models.DateField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    certificate = models.FileField(upload_to="certificates/", max_length=500, blank=True, null=True)
    status = models.CharField(max_length=50, default="released")
    external_erp_id = models.CharField(max_length=100, blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "batches"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.batch_number} - {self.product.name}"
