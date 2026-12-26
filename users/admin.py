from django.contrib import admin
from django.contrib.admin.forms import AdminPasswordChangeForm as SitePasswordChangeForm
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import AdminPasswordChangeForm
from django.core.exceptions import PermissionDenied
from django.db import transaction

from .models import User
from .services.user_service import save_password_and_revoke_refresh_tokens


class RevokeRefreshTokensMixin:
    def save(self, commit=True):
        user = super().save(commit=False)
        if commit:
            save_password_and_revoke_refresh_tokens(user)
        return user


class ERPAdminPasswordChangeForm(RevokeRefreshTokensMixin, AdminPasswordChangeForm):
    pass


class ERPSitePasswordChangeForm(RevokeRefreshTokensMixin, SitePasswordChangeForm):
    pass


admin.site.password_change_form = ERPSitePasswordChangeForm


@admin.register(User)
class ERPUserAdmin(UserAdmin):
    change_password_form = ERPAdminPasswordChangeForm
    fieldsets = UserAdmin.fieldsets + (("ERP", {"fields": ("role", "phone")}),)
    add_fieldsets = UserAdmin.add_fieldsets + fieldsets[1:3] + fieldsets[-1:]

    def has_change_permission(self, request, obj=None):
        if not request.user.is_superuser:
            if request.user.role != User.Roles.ADMIN:
                return False
            if obj and (obj.is_superuser or obj.role == User.Roles.ADMIN):
                return False
        return super().has_change_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        if not request.user.is_superuser:
            return ("is_superuser", "is_staff", "groups", "user_permissions")
        return super().get_readonly_fields(request, obj)

    def save_model(self, request, obj, form, change):
        if change:
            # Never restore a stale password from an ordinary user edit.
            current = User.objects.select_for_update().get(pk=obj.pk)
            if not self.has_change_permission(request, current):
                raise PermissionDenied
            obj.password = current.password
        if obj.is_superuser:
            obj.role = User.Roles.ADMIN
        super().save_model(request, obj, form, change)

    @transaction.atomic
    def user_change_password(self, request, id, form_url=""):
        if request.method == "POST":
            User.objects.select_for_update().filter(pk=id).first()
        return super().user_change_password(request, id, form_url)
