from django.db import transaction
from django.db.models import Q
from rest_framework.exceptions import ValidationError
from common.validators.hr_queries import validate_hr_query
from rest_framework import viewsets

from organization.services.access_service import (
    get_accessible_branches,
)
import logging

from notifications.services.notification_service import (
    notify_admins_and_managers,
)
from datetime import date as python_date
from drf_spectacular.utils import (
    extend_schema, extend_schema_view,
    OpenApiParameter,
    OpenApiTypes,
)
from organization.models import Branch
from .services.attendance_service import check_open_period
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework import status
from .models import Attendance
from .serializers import AttendanceSerializer,DailyAttendanceSerializer,BulkAttendanceSerializer
from .permissions import CanManageAttendance
from employees.models import Employee
from .services.attendance_service import (
    save_bulk_attendance,
)

logger = logging.getLogger(__name__)
@extend_schema_view(list=extend_schema(parameters=[
    OpenApiParameter("branch", int),
    OpenApiParameter("start_date", OpenApiTypes.DATE),
    OpenApiParameter("end_date", OpenApiTypes.DATE),
]))
class AttendanceViewSet(viewsets.ModelViewSet):

    serializer_class = AttendanceSerializer
    permission_classes = [CanManageAttendance]

    def _lock_attendance(self, instance=None, data=None):
        data = data or {}
        employee = data.get("employee") or instance.employee
        day = data.get("date") or instance.date
        ids = {employee.pk}
        if instance:
            ids.add(instance.employee_id)
        locked = {
            e.pk: e for e in Employee.objects.select_for_update().filter(pk__in=ids).order_by("pk")
        }
        if instance:
            current = Attendance.objects.select_for_update().filter(pk=instance.pk).first()
            if not current or (current.employee_id, current.date) != (instance.employee_id, instance.date):
                raise ValidationError({"detail": "Attendance changed. Reload and retry."})
            check_open_period([current.employee_id], current.date)
        if data:
            check_open_period([employee.pk], day)
            duplicates = Attendance.objects.filter(employee=employee, date=day)
            if instance:
                duplicates = duplicates.exclude(pk=instance.pk)
            if duplicates.exists():
                raise ValidationError({"detail": "Attendance already exists for this date."})
        for item in locked.values():
            self.get_serializer().validate_employee(item)

    @transaction.atomic
    def perform_create(self, serializer):
        self._lock_attendance(data=serializer.validated_data)
        serializer.save()

    @transaction.atomic
    def perform_update(self, serializer):
        self._lock_attendance(serializer.instance, serializer.validated_data)
        serializer.instance.refresh_from_db()
        serializer.save()

    @transaction.atomic
    def perform_destroy(self, instance):
        self._lock_attendance(instance)
        instance.delete()

    def get_queryset(self):
        validate_hr_query(
            self.request.query_params, "employee", "month", "year", "date", "start_date", "end_date",
            statuses=Attendance.Status.values
        )

        user = self.request.user

        queryset = (
            Attendance.objects
            .select_related(
                "employee",
                "employee__branch",
            )
            .order_by("-date")
        )

        # ADMIN / SUPERUSER → all active branches
        if (
            user.is_superuser
            or user.role == "ADMIN"
        ):
            pass

        # MANAGER / STAFF → only accessible branches
        else:
            accessible_branch_ids = (
                get_accessible_branches(user)
                .values_list(
                    "id",
                    flat=True,
                )
            )

            queryset = queryset.filter(
                employee__branch_id__in=accessible_branch_ids
            )

        # -----------------------------
        # Filters
        # -----------------------------

        if self.action == "list" and "branch" in self.request.query_params:
            branch = self.request.query_params["branch"]
            validate_hr_query(self.request.query_params, "branch")
            if not branch.isdecimal():
                raise ValidationError({"branch": "Invalid filter value."})
            queryset = queryset.filter(employee__branch_id=branch)

        employee = self.request.query_params.get(
            "employee"
        )

        date = self.request.query_params.get(
            "date"
        )

        status = self.request.query_params.get(
            "status"
        )

        year = self.request.query_params.get(
            "year"
        )

        month = self.request.query_params.get(
            "month"
        )

        start_date = self.request.query_params.get(
            "start_date"
        )

        end_date = self.request.query_params.get(
            "end_date"
        )

        designation = self.request.query_params.get(
            "designation"
        )

        search = self.request.query_params.get(
            "search"
        )

        if employee:
            queryset = queryset.filter(
                employee_id=employee
            )

        if date:
            queryset = queryset.filter(
                date=date
            )

        if status:
            queryset = queryset.filter(
                status=status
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

        if designation:
            queryset = queryset.filter(
                employee__designation__iexact=designation
            )

        if search:
            queryset = queryset.filter(
                employee__name__icontains=search
            )

        return queryset
    

    @extend_schema(
    parameters=[
        OpenApiParameter(
            name="branch",
            type=OpenApiTypes.INT,
            location=OpenApiParameter.QUERY,
            required=True,
            description="Branch ID.",
        ),
        OpenApiParameter(
            name="date",
            type=OpenApiTypes.DATE,
            location=OpenApiParameter.QUERY,
            required=True,
            description="Attendance date in YYYY-MM-DD format.",
        ),
    ],
    responses=DailyAttendanceSerializer(many=True),
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="daily",
    )
    def daily(self, request):
        validate_hr_query(request.query_params, "branch")

        branch_id = request.query_params.get(
            "branch"
        )

        attendance_date = request.query_params.get(
            "date"
        )

        if not branch_id:
            return Response(
                {
                    "detail": "branch is required."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not attendance_date:
            return Response(
                {
                    "detail": "date is required."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ------------------------------------------------
        # Validate date
        # ------------------------------------------------

        try:
            attendance_date = python_date.fromisoformat(
                attendance_date
            )
        except ValueError:
            return Response(
                {
                    "detail": (
                        "Invalid date format. "
                        "Use YYYY-MM-DD."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = request.user

        # ------------------------------------------------
        # Validate branch access
        # ------------------------------------------------

        if not (
            user.is_superuser
            or user.role == "ADMIN"
        ):

            if not get_accessible_branches(user).filter(
                pk=branch_id
            ).exists():

                return Response(
                    {
                        "detail": (
                            "You do not have access "
                            "to this branch."
                        )
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

        # ------------------------------------------------
        # Get active employees in branch
        # ------------------------------------------------

        employees = (
            Employee.objects
            .filter(
                branch_id=branch_id,
                is_active=True,
            )
            .order_by("name")
        )

        # ------------------------------------------------
        # Get existing attendance for this date
        # ------------------------------------------------

        employee_ids = employees.values_list(
            "id",
            flat=True,
        )

        attendance_records = (
            Attendance.objects
            .filter(
                employee_id__in=employee_ids,
                date=attendance_date,
            )
        )

        attendance_map = {
            record.employee_id: record
            for record in attendance_records
        }

        # ------------------------------------------------
        # Build daily response
        # ------------------------------------------------

        data = []

        for employee in employees:

            attendance = attendance_map.get(
                employee.id
            )

            data.append(
                {
                    "employee": employee.id,
                    "employee_name": employee.name,
                    "designation": employee.designation,
                    "status": (
                        attendance.status
                        if attendance
                        else None
                    ),
                    "is_paid": attendance.is_paid if attendance else True,

                    "remarks": (
                        attendance.remarks
                        if attendance
                        else ""
                    ),
                }
            )

        serializer = DailyAttendanceSerializer(
            data,
            many=True,
        )

        return Response(
            serializer.data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        request=BulkAttendanceSerializer,
        responses=AttendanceSerializer(many=True),
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="bulk",
    )
    def bulk(self, request):

        serializer = BulkAttendanceSerializer(
            data=request.data
        )

        serializer.is_valid(
            raise_exception=True
        )

        branch_id = serializer.validated_data[
            "branch"
        ]

        attendance_date = serializer.validated_data[
            "date"
        ]

        records = serializer.validated_data[
            "records"
        ]

        user = request.user

        # -----------------------------------------
        # Check branch access
        # -----------------------------------------

        if not (
            user.is_superuser
            or user.role == "ADMIN"
        ):

            if not get_accessible_branches(user).filter(
                pk=branch_id
            ).exists():

                return Response(
                    {
                        "detail": (
                            "You do not have access "
                            "to this branch."
                        )
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

        # -----------------------------------------
        # Save attendance
        # -----------------------------------------

        try:

            result = save_bulk_attendance(
                branch_id=branch_id,
                attendance_date=attendance_date,
                records=records,
            )

        except ValueError as exc:

            return Response(
                {
                    "detail": str(exc)
                },
                status=status.HTTP_400_BAD_REQUEST,
            )        
        # -----------------------------------------
        # Notify relevant admins and managers
        # -----------------------------------------

        created_count = result["created_count"]
        updated_count = result["updated_count"]

        if created_count or updated_count:
            if created_count and updated_count:
                title = "Attendance Saved"
                message = (
                    f"Attendance for {attendance_date} was saved: "
                    f"{created_count} new records and "
                    f"{updated_count} updated records."
                )
            elif created_count:
                title = "Attendance Recorded"
                message = (
                    f"{created_count} attendance records were "
                    f"recorded for {attendance_date}."
                )
            else:
                title = "Attendance Updated"
                message = (
                    f"{updated_count} attendance records were "
                    f"updated for {attendance_date}."
                )

            try:
                notify_admins_and_managers(
                    notification_type="INFO",
                    title=title,
                    message=message,
                    module="ATTENDANCE",
                    object_id=None,
                    branch=Branch.objects.get(pk=branch_id),
                )
            except Exception:
                logger.exception(
                    "Failed to create attendance notification for branch %s",
                    branch_id,
                )
        # -----------------------------------------
        # Serialize results
        # -----------------------------------------

        response_serializer = AttendanceSerializer(
            result["records"],
            many=True,
            context={
                "request": request,
            },
        )

        return Response(
            {
                "message": (
                    "Attendance saved successfully."
                ),
                "created_count": (
                    result["created_count"]
                ),
                "updated_count": (
                    result["updated_count"]
                ),
                "records": response_serializer.data,
            },
            status=status.HTTP_200_OK,
        )
    

    @extend_schema(
    parameters=[
        OpenApiParameter(
            name="branch",
            type=OpenApiTypes.INT,
            required=True,
        ),
        OpenApiParameter(
            name="month",
            type=OpenApiTypes.INT,
            required=True,
        ),
        OpenApiParameter(
            name="year",
            type=OpenApiTypes.INT,
            required=True,
        ),
    ],
    responses=OpenApiTypes.OBJECT,
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="summary",
    )
    def summary(self, request):
        validate_hr_query(request.query_params, "branch", "year")

        branch_id = request.query_params.get("branch")
        month = request.query_params.get("month")
        year = request.query_params.get("year")

        if not branch_id or not month or not year:
            return Response(
                {
                    "detail": "branch, month and year are required."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            month = int(month)
            year = int(year)
            branch_id = int(branch_id)
        except ValueError:
            return Response(
                {
                    "detail": "branch, month and year must be valid integers."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if month < 1 or month > 12:
            return Response(
                {
                    "detail": "month must be between 1 and 12."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = request.user

        # Branch access check
        if not (
            user.is_superuser
            or user.role == "ADMIN"
        ):
            if not get_accessible_branches(user).filter(
                pk=branch_id
            ).exists():
                return Response(
                    {
                        "detail": "You do not have access to this branch."
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

        # Get attendance records for the month
        attendance_records = Attendance.objects.filter(
            employee__branch_id=branch_id,
            date__year=year,
            date__month=month,
        )

        # Group records by employee
        attendance_by_employee = {}

        for record in attendance_records:
            attendance_by_employee.setdefault(
                record.employee_id,
                []
            ).append(record)

        # Keep the active roster and any former employees marked in this month.
        employees = Employee.objects.filter(
            Q(is_active=True) | Q(pk__in=attendance_by_employee.keys()),
            branch_id=branch_id,
        ).order_by("name")

        results = []

        for employee in employees:

            records = attendance_by_employee.get(
                employee.id,
                []
            )

            present = sum(
                1 for record in records
                if record.status == Attendance.Status.PRESENT
            )

            absent = sum(
                1 for record in records
                if record.status == Attendance.Status.ABSENT
            )

            half_day = sum(
                1 for record in records
                if record.status == Attendance.Status.HALF_DAY
            )

            leave = sum(
                1 for record in records
                if record.status == Attendance.Status.LEAVE
            )

            results.append(
                {
                    "employee": employee.id,
                    "employee_name": employee.name,
                    "designation": employee.designation,
                    "present": present,
                    "absent": absent,
                    "half_day": half_day,
                    "leave": leave,
                    "total_marked_days": len(records),
                }
            )

        return Response(
            {
                "branch": branch_id,
                "month": month,
                "year": year,
                "employees": results,
            },
            status=status.HTTP_200_OK,
        )


    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="month",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Month (1-12).",
            ),
            OpenApiParameter(
                name="year",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Year.",
            ),
        ],
        responses=OpenApiTypes.OBJECT,
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"employee-summary/(?P<employee_id>\d+)",
    )
    def employee_summary(self, request, employee_id=None):
        validate_hr_query(request.query_params, "year")

        month = request.query_params.get("month")
        year = request.query_params.get("year")

        # -----------------------------------------
        # Validate parameters
        # -----------------------------------------

        if not month or not year:
            return Response(
                {
                    "detail": "month and year are required."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            month = int(month)
            year = int(year)
            employee_id = int(employee_id)

        except ValueError:
            return Response(
                {
                    "detail": (
                        "employee_id, month and year "
                        "must be valid integers."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if month < 1 or month > 12:
            return Response(
                {
                    "detail": "month must be between 1 and 12."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -----------------------------------------
        # Get employee
        # -----------------------------------------

        try:
            employee = (
                Employee.objects
                .select_related("branch")
                .get(
                    Q(is_active=True) | Q(pk__in=Attendance.objects.filter(
                        employee_id=employee_id, date__year=year, date__month=month,
                    ).values("employee_id")),
                    id=employee_id,
                )
            )

        except Employee.DoesNotExist:
            return Response(
                {
                    "detail": "Employee not found."
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # -----------------------------------------
        # Check branch access
        # -----------------------------------------

        user = request.user

        if not (
            user.is_superuser
            or user.role == "ADMIN"
        ):

            if not get_accessible_branches(user).filter(
                pk=employee.branch_id
            ).exists():

                return Response(
                    {
                        "detail": (
                            "You do not have access "
                            "to this employee."
                        )
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

        # -----------------------------------------
        # Get employee attendance
        # -----------------------------------------

        attendance_records = Attendance.objects.filter(
            employee_id=employee.id,
            date__year=year,
            date__month=month,
        )

        # -----------------------------------------
        # Calculate summary
        # -----------------------------------------

        present = attendance_records.filter(
            status=Attendance.Status.PRESENT
        ).count()

        absent = attendance_records.filter(
            status=Attendance.Status.ABSENT
        ).count()

        half_day = attendance_records.filter(
            status=Attendance.Status.HALF_DAY
        ).count()

        leave = attendance_records.filter(
            status=Attendance.Status.LEAVE
        ).count()

        total_marked_days = attendance_records.count()

        # -----------------------------------------
        # Response
        # -----------------------------------------

        return Response(
            {
                "employee": employee.id,
                "employee_name": employee.name,
                "designation": employee.designation,
                "branch": employee.branch_id,
                "month": month,
                "year": year,
                "present": present,
                "absent": absent,
                "half_day": half_day,
                "leave": leave,
                "total_marked_days": total_marked_days,
            },
            status=status.HTTP_200_OK,
        )    

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="branch",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Filter by branch ID.",
            ),
            OpenApiParameter(
                name="employee",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Filter by employee ID.",
            ),
            OpenApiParameter(
                name="month",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Filter by month (1-12).",
            ),
            OpenApiParameter(
                name="year",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Filter by year.",
            ),
            OpenApiParameter(
                name="start_date",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description="Start date (YYYY-MM-DD).",
            ),
            OpenApiParameter(
                name="end_date",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description="End date (YYYY-MM-DD).",
            ),
            OpenApiParameter(
                name="is_paid",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="Filter by paid or unpaid leave.",
            ),
            OpenApiParameter(
                name="search",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Search employee name.",
            ),
        ],
        responses=AttendanceSerializer(many=True),
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="leaves",
    )
    def leaves(self, request):
        validate_hr_query(request.query_params, "branch")
        queryset = self.get_queryset().filter(
            status=Attendance.Status.LEAVE,
        )

        branch = request.query_params.get("branch")
        employee = request.query_params.get("employee")
        month = request.query_params.get("month")
        year = request.query_params.get("year")
        start_date = request.query_params.get("start_date")
        end_date = request.query_params.get("end_date")
        is_paid = request.query_params.get("is_paid")
        search = request.query_params.get("search")

        if branch:
            queryset = queryset.filter(
                employee__branch_id=branch,
            )

        if employee:
            queryset = queryset.filter(
                employee_id=employee,
            )

        if month:
            queryset = queryset.filter(
                date__month=month,
            )

        if year:
            queryset = queryset.filter(
                date__year=year,
            )

        if start_date:
            queryset = queryset.filter(
                date__gte=start_date,
            )

        if end_date:
            queryset = queryset.filter(
                date__lte=end_date,
            )

        if is_paid is not None:
            if is_paid.lower() not in ("true", "false"):
                return Response(
                    {"detail": "is_paid must be true or false."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            queryset = queryset.filter(
                is_paid=is_paid.lower() == "true",
            )

        if search:
            queryset = queryset.filter(
                employee__name__icontains=search,
            )

        serializer = self.get_serializer(
            queryset,
            many=True,
        )

        return Response(
            serializer.data,
            status=status.HTTP_200_OK,
        )
