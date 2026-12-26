from django import forms
from django.contrib import admin
from rest_framework.exceptions import ValidationError

from .models import Employee, EmployeeSalaryHistory
from .services.salary_validation import validate_salary_data


SALARY_FIELDS = ("salary_type", "monthly_salary", "daily_wage", "biweekly_salary")


class EmployeeAdminForm(forms.ModelForm):
    def clean(self):
        data = super().clean()
        if self.instance._state.adding:
            try:
                validate_salary_data(**{field: data.get(field) for field in SALARY_FIELDS})
            except ValidationError as exc:
                for field, errors in exc.detail.items():
                    self.add_error(field, errors)
        return data


@admin.register(Employee)
class EmployeeAdmin(admin.ModelAdmin):
    form = EmployeeAdminForm

    def get_readonly_fields(self, request, obj=None):
        return SALARY_FIELDS if obj else ()

    def save_model(self, request, obj, form, change):
        if change:
            obj.refresh_from_db(fields=SALARY_FIELDS, from_queryset=Employee.objects.select_for_update())
        super().save_model(request, obj, form, change)
        if not change:
            EmployeeSalaryHistory.objects.create(
                employee=obj, effective_from=obj.joining_date, reason="Initial salary",
                created_by=request.user, **{field: getattr(obj, field) for field in SALARY_FIELDS},
            )
