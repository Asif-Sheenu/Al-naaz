from django.db import transaction
from rest_framework.exceptions import ValidationError
from inventory.services.idempotency_service import (
    IdempotencyConflict, complete_idempotent_operation, start_idempotent_operation,
)
from salary.services.generate_salary import validate_advance_commitment
from salary.services.payment_service import disburse_advance
from users.permissions import IsAdmin
from .serializers import DisbursementSerializer, DisbursementResponseSerializer
from employees.models import Employee
from django.utils import timezone
from users.permissions import (
    IsAdminOrManager,
    IsAdminOrStaff,
)
from notifications.models import Notification
from notifications.services.notification_service import (
    notify_admins_and_managers,
    notify_user,
)
from common.validators.hr_queries import validate_hr_query
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from organization.services.access_service import (
    get_accessible_branches,
)
from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiParameter, OpenApiTypes
from .models import Advance
from .serializers import AdvanceSerializer
from .pagination import StandardPagination
from django.shortcuts import get_object_or_404
from notifications.services.audit_service import log_activity


@extend_schema_view(list=extend_schema(parameters=[
    OpenApiParameter("branch", int),
    OpenApiParameter("start_date", OpenApiTypes.DATE),
    OpenApiParameter("end_date", OpenApiTypes.DATE),
]))
class AdvanceViewSet(viewsets.ModelViewSet):

    serializer_class = AdvanceSerializer
    permission_classes = [IsAdminOrStaff]
    pagination_class = StandardPagination

    # Don't allow arbitrary PUT/PATCH/DELETE
    http_method_names = [
        "get",
        "post",
        "head",
        "options",
    ]

    def _lock_advance(self, pk):
        # Lock employee first, as in disbursement and payroll generation.
        advance = get_object_or_404(Advance, pk=pk)
        employee = Employee.objects.select_for_update().get(pk=advance.employee_id)
        advance = Advance.objects.select_for_update().get(pk=pk)
        advance.employee = employee
        return advance

    @extend_schema(request=DisbursementSerializer, responses=DisbursementResponseSerializer)
    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    def disburse(self, request, pk=None):
        advance = self.get_object()
        data = DisbursementSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            advance = disburse_advance(advance, user=request.user, **data.validated_data)
        except ValueError as exc:
            raise ValidationError({"message": str(exc)}) from exc
        return Response({
            "message": "Advance disbursed successfully.",
            "advance": self.get_serializer(advance).data,
        })

    def user_can_access_advance(self, user, advance):

        if user.is_superuser or user.role == "ADMIN":
            return True

        return get_accessible_branches(user).filter(
            pk=advance.employee.branch_id
        ).exists()

    def get_queryset(self):
        validate_hr_query(
            self.request.query_params, "employee", "month", "year", "start_date", "end_date", statuses=Advance.Status.values
        )
        user = self.request.user

        queryset = (
            Advance.objects
            .select_related(
                "employee",
                "employee__branch",
                "requested_by",
                "approved_by",
            )
            .order_by("-date")
        )

        # Branch access
        if not (
            user.is_superuser
            or user.role == "ADMIN"
        ):
            accessible_branch_ids = (
                get_accessible_branches(user)
                .values_list("id", flat=True)
            )

            queryset = queryset.filter(
                employee__branch_id__in=accessible_branch_ids
            )

        # Existing filters
        if self.action == "list" and "branch" in self.request.query_params:
            branch = self.request.query_params["branch"]
            validate_hr_query(self.request.query_params, "branch")
            if not branch.isdecimal():
                raise ValidationError({"branch": "Invalid filter value."})
            queryset = queryset.filter(employee__branch_id=branch)

        employee = self.request.query_params.get("employee")
        month = self.request.query_params.get("month")
        year = self.request.query_params.get("year")
        start_date = self.request.query_params.get("start_date")
        end_date = self.request.query_params.get("end_date")
        search = self.request.query_params.get("search")
        status_filter = self.request.query_params.get("status")

        if employee:
            queryset = queryset.filter(
                employee_id=employee
            )

        if month:
            queryset = queryset.filter(
                date__month=month
            )

        if year:
            queryset = queryset.filter(
                date__year=year
            )

        if self.action == "list" or (start_date and end_date):
            if start_date:
                queryset = queryset.filter(date__gte=start_date)
            if end_date:
                queryset = queryset.filter(date__lte=end_date)

        if search:
            queryset = queryset.filter(
                employee__name__icontains=search
            )

        if status_filter:
            queryset = queryset.filter(
                status=status_filter
            )

        return queryset                                         

    
    # --------------------------------------------------
    # CREATE ADVANCE
    # --------------------------------------------------

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        if "Idempotency-Key" not in request.headers:
            return super().create(request, *args, **kwargs)
        record, created = start_idempotent_operation(request=request, operation="advance.create")
        if not created:
            advance = self.get_queryset().filter(pk=record.resource_id).first()
            if not advance:
                raise IdempotencyConflict("The original advance is unavailable.")
            return Response(self.get_serializer(advance).data, status=record.response_status_code)
        response = super().create(request, *args, **kwargs)
        complete_idempotent_operation(
            record=record, resource_type="Advance", resource_id=response.data["id"],
            response_status_code=response.status_code,
        )
        return response

    @transaction.atomic
    def perform_create(self, serializer):

        employee = serializer.validated_data["employee"]
        employee = Employee.objects.select_for_update().get(pk=employee.pk)
        serializer.validate_employee(employee)
        advance = serializer.save(employee=employee, requested_by=self.request.user)

        log_activity(
            user=self.request.user,
            action="CREATE",
            module="ADVANCE",
            object_id=advance.id,
            description=(
                f"Requested employee advance "
                f"of ₹{advance.amount}"
            ),
            new_data={
                "employee": advance.employee.name,
                "amount": str(advance.amount),
                "date": str(advance.date),
                "reason": advance.reason,
                "remarks": advance.remarks,
                "status": advance.status,
            },
        )

        notify_admins_and_managers(
            notification_type=Notification.NotificationType.APPROVAL,
            title="New Advance Request",
            message=(
                f"{self.request.user.username} requested "
                f"an advance of ₹{advance.amount} "
                f"for {advance.employee.name}."
            ),
            module="ADVANCE",
            object_id=advance.id,
            branch=advance.employee.branch,
        )

    # --------------------------------------------------
    # APPROVE ADVANCE
    # --------------------------------------------------

    @extend_schema(
        request=None,
        )
    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAdminOrManager],
    )
    @transaction.atomic
    def approve(self, request, pk=None):

        advance = self._lock_advance(pk)

        if not self.user_can_access_advance(
            request.user,
            advance,
        ):
            return Response(
                {
                    "message": (
                        "You do not have access to this "
                        "advance request."
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        if advance.status != Advance.Status.PENDING:
            return Response(
                {
                    "message": (
                        "This request has already "
                        "been processed."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            validate_advance_commitment(advance.employee, advance)
        except ValueError as exc:
            raise ValidationError({"message": str(exc)}) from exc

        advance.status = Advance.Status.APPROVED
        advance.approved_by = request.user
        advance.approved_at = timezone.now()

        advance.save(
            update_fields=[
                "status",
                "approved_by",
                "approved_at",
            ]
        )

        log_activity(
            user=request.user,
            action="APPROVE",
            module="ADVANCE",
            object_id=advance.id,
            description=(
                f"Approved employee advance "
                f"of ₹{advance.amount}"
            ),
         
            new_data={
                "employee": advance.employee.name,
                "amount": str(advance.amount),
                "date": str(advance.date),
                "status": advance.status,
                "approved_by": request.user.username,
                "approved_at": str(
                    advance.approved_at
                ),
            },
        )
        notify_user(
            user=advance.requested_by,
            notification_type=Notification.NotificationType.INFO,
            title="Advance Approved",
            message=(
                f"Your advance request of ₹{advance.amount} "
                f"for {advance.employee.name} has been approved "
                f"by {request.user.username}."
            ),
            module="ADVANCE",
            object_id=advance.id,
        )
        return Response(
            {
                "message": (
                    "Advance approved successfully."
                )
            },
            status=status.HTTP_200_OK,
        )

    # --------------------------------------------------
    # REJECT ADVANCE
    # --------------------------------------------------

    @extend_schema(
        request=None,
        )
    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAdminOrManager],
    )
    @transaction.atomic
    def reject(self, request, pk=None):

        advance = self._lock_advance(pk)

        if not self.user_can_access_advance(
            request.user,
            advance,
        ):
            return Response(
                {
                    "message": (
                        "You do not have access to this "
                        "advance request."
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )   

        if advance.status != Advance.Status.PENDING:
            return Response(
                {
                    "message": (
                        "This request has already "
                        "been processed."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )        
        advance.status = Advance.Status.REJECTED
        advance.approved_by = request.user
        advance.approved_at = timezone.now()

        advance.save(
            update_fields=[
                "status",
                "approved_by",
                "approved_at",
            ]
        )

        log_activity(
            user=request.user,
            action="REJECT",
            module="ADVANCE",
            object_id=advance.id,
            description=(
                f"Rejected employee advance "
                f"of ₹{advance.amount}"
            ),
            new_data={
                "employee": advance.employee.name,
                "amount": str(advance.amount),
                "date": str(advance.date),
                "status": advance.status,
                "rejected_by": request.user.username,
                "rejected_at": str(
                    advance.approved_at
                ),
            },
        )
        notify_user(
            user=advance.requested_by,
            notification_type=Notification.NotificationType.WARNING,
            title="Advance Rejected",
            message=(
                f"Your advance request of ₹{advance.amount} "
                f"for {advance.employee.name} has been rejected "
                f"by {request.user.username}."
            ),
            module="ADVANCE",
            object_id=advance.id,
        )
        return Response(
            {
                "message": (
                    "Advance rejected successfully."
                )
            },
            status=status.HTTP_200_OK,
        )