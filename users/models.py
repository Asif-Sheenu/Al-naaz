from django.contrib.auth.models import AbstractUser, UserManager
from django.db import models


class ERPUserManager(UserManager):
    # Django shares this step across sync and async creation after flag validation.
    def _create_user_object(self, username, email, password, **extra_fields):
        if extra_fields.get("is_superuser"):
            extra_fields["role"] = self.model.Roles.ADMIN
        return super()._create_user_object(username, email, password, **extra_fields)


class User(AbstractUser):
    objects = ERPUserManager()

    class Roles(models.TextChoices):
        ADMIN = "ADMIN", "Admin"
        MANAGER = "MANAGER", "Manager"
        STAFF = "STAFF", "Staff"

    role = models.CharField(
        max_length=20,
        choices=Roles.choices,
        default=Roles.STAFF
    )

    phone = models.CharField(
        max_length=15,
        blank=True,
        null=True
    )

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    def __str__(self):
        return self.username
