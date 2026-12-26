from django.db import transaction
from django.db.models import Prefetch
from rest_framework.decorators import action
from drf_spectacular.openapi import AutoSchema
from drf_spectacular.plumbing import ResolvedComponent
from drf_spectacular.utils import OpenApiResponse
from rest_framework.exceptions import PermissionDenied, NotFound
from .serializers import AdminPasswordResetSerializer, PasswordResetResponseSerializer
from .services.user_service import save_password_and_revoke_refresh_tokens
from django.shortcuts import render
from organization.models import Branch
from organization.services.access_service import get_accessible_branches
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from .permissions import IsAdmin
from .serializers import UserSerializer,UserUpdateSerializer,LoginSerializer,ManagedUserCreateSerializer,ManagedUserSerializer,ManagedUserUpdateSerializer,ProfileSerializer
from rest_framework import status,viewsets
from rest_framework import generics
from .models import User
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from django.contrib.auth import authenticate
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from drf_spectacular.utils import extend_schema
from .services.user_service import create_managed_user
from users.permissions import (
    IsAdminOrManager,
    IsAdminOrStaff,
)
from .serializers import ChangePasswordSerializer
from rest_framework_simplejwt.settings import api_settings
from .serializers import (
    UserSerializer,
    UserUpdateSerializer,
    LoginSerializer,
    ManagedUserCreateSerializer,
    ManagedUserSerializer,
    ManagedUserUpdateSerializer,
    ProfileSerializer,
)
from rest_framework.permissions import AllowAny
from rest_framework.exceptions import AuthenticationFailed, ValidationError



class LoginView(APIView):

    permission_classes = []
    @extend_schema(
    request=LoginSerializer,
    responses=UserSerializer
    )
    def post(self, request):

        username = request.data.get("username")
        password = request.data.get("password")

        user = authenticate(
            username=username,
            password=password
        )

        if user is None:
            return Response(
                {"message": "Invalid username or password !","error": "Invalid username or password"},
                status=status.HTTP_401_UNAUTHORIZED
            )

        with transaction.atomic():
            # A reset may have completed after authenticate() checked the old password.
            current = User.objects.select_for_update().filter(pk=user.pk, is_active=True).first()
            if not current or current.password != user.password:
                return Response(
                    {"message": "Invalid username or password !", "error": "Invalid username or password"},
                    status=status.HTTP_401_UNAUTHORIZED,
                )
            refresh = RefreshToken.for_user(current)
        access = refresh.access_token

        serializer = UserSerializer(user)

        response = Response(
            {
                "message": "Login successful",
                "user": serializer.data
            },
            status=status.HTTP_200_OK
        )

        response.set_cookie(
            key="access_token",
            value=str(access),
            httponly=True,
            secure=True,
            samesite="None",
            max_age=int(
                api_settings.ACCESS_TOKEN_LIFETIME.total_seconds()
            ),
            path="/",
        )

        response.set_cookie(
            key="refresh_token",
            value=str(refresh),
            httponly=True,
            secure=True,
            samesite="None",
            max_age=int(
                api_settings.REFRESH_TOKEN_LIFETIME.total_seconds()
            ),
            path="/",
        )

        return response


class ProfileView(APIView):

    permission_classes = []

    def get(self, request):

        serializer = UserSerializer(request.user)

        return Response(serializer.data)

# create staff 

class StaffCreateView(APIView): 

    permission_classes = [IsAdmin]

    def post(self, request):

        serializer = UserSerializer(data=request.data)

        if serializer.is_valid():

            serializer.save()

            return Response(
                serializer.data,
                status=status.HTTP_201_CREATED
            )

        return Response(
            serializer.errors,
            status=status.HTTP_400_BAD_REQUEST
        )    


# all staff 
# 

def accessible_users(user, queryset):
    queryset = queryset.filter(is_superuser=False)
    if user.is_superuser or user.role == User.Roles.ADMIN:
        return queryset
    branches = get_accessible_branches(user)
    return queryset.filter(branches__in=branches).distinct().prefetch_related(
        Prefetch("branches", queryset=Branch.objects.filter(pk__in=branches))
    )


class StaffListView(generics.ListAPIView):

    serializer_class = UserSerializer
    permission_classes = [IsAdminOrManager]

    def get_queryset(self):
        return accessible_users(self.request.user, User.objects.filter(role=User.Roles.STAFF))


# update staff  

class StaffUpdateView(generics.UpdateAPIView):

    serializer_class = UserUpdateSerializer
    permission_classes = [IsAdminOrManager]

    def get_queryset(self):
        return accessible_users(self.request.user, User.objects.filter(role=User.Roles.STAFF))

    def perform_update(self, serializer):
        role = serializer.validated_data.get("role", serializer.instance.role)
        if role != serializer.instance.role and not IsAdmin().has_permission(self.request, self):
            raise ValidationError({"role": "Only administrators can change staff roles."})
        serializer.save()


# delete staff 

class StaffDeactivateView(generics.UpdateAPIView):

    queryset = User.objects.filter(role=User.Roles.STAFF, is_superuser=False)
    permission_classes = [IsAdmin]

    def patch(self, request, *args, **kwargs):

        staff = self.get_object()

        staff.is_active = False

        staff.save()

        return Response({
            "message":"Staff account deactivated."
        })


class RefreshView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        refresh_token = request.COOKIES.get("refresh_token")

        if not refresh_token:
            response = Response(
                {
                    "error": "Refresh token missing. Please log in again."
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )
            self.clear_auth_cookies(response)
            return response

        serializer = TokenRefreshSerializer(
            data={"refresh": refresh_token}
        )

        try:
            token = RefreshToken(refresh_token)
            with transaction.atomic():
                User.objects.select_for_update().only("pk").get(pk=token[api_settings.USER_ID_CLAIM])
                serializer.is_valid(raise_exception=True)

        except (TokenError, ValidationError, AuthenticationFailed, User.DoesNotExist):
            response = Response(
                {
                    "error": (
                        "Refresh token expired or invalid. "
                        "Please log in again."
                    )
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )
            self.clear_auth_cookies(response)
            return response

        tokens = serializer.validated_data

        response = Response(
            {
                "message": "Token refreshed successfully"
            },
            status=status.HTTP_200_OK,
        )

        response.set_cookie(
            key="access_token",
            value=tokens["access"],
            httponly=True,
            secure=True,
            samesite="None",
            max_age=int(
                api_settings.ACCESS_TOKEN_LIFETIME.total_seconds()
            ),
            path="/",
        )

        # With rotation enabled, Simple JWT returns a new refresh token.
        if "refresh" in tokens:
            response.set_cookie(
                key="refresh_token",
                value=tokens["refresh"],
                httponly=True,
                secure=True,
                samesite="None",
                max_age=int(
                    api_settings.REFRESH_TOKEN_LIFETIME.total_seconds()
                ),
                path="/",
            )

        return response

    @staticmethod
    def clear_auth_cookies(response):
        for name in ("access_token", "refresh_token"):
            response.set_cookie(
                name, "", max_age=0, expires="Thu, 01 Jan 1970 00:00:00 GMT",
                path="/", httponly=True, secure=True, samesite="None",
            )

class LogoutView(APIView):

    permission_classes = []
    authentication_classes = []

    def post(self, request):

        refresh_token = request.COOKIES.get("refresh_token")
        if refresh_token:
            try:
                RefreshToken(refresh_token).blacklist()
            except TokenError:
                # Expired, invalid and already revoked tokens cannot be refreshed.
                pass

        response = Response(
            {
                "message": "Logged out successfully"
            }
        )

        RefreshView.clear_auth_cookies(response)

        return response        

    

class PasswordResetSchema(AutoSchema):
    def get_auth(self):
        self.registry.register_on_missing(ResolvedComponent(
            name="AccessCookie", type=ResolvedComponent.SECURITY_SCHEMA,
            schema={"type": "apiKey", "in": "cookie", "name": "access_token"},
            object=self.__class__,
        ))
        return [{"AccessCookie": []}]


class UserManagementViewSet(viewsets.ModelViewSet):

    queryset = (
        User.objects
        .filter(
            role__in=[
                User.Roles.MANAGER,
                User.Roles.STAFF,
            ]
        )
        .order_by("username")
    )

    permission_classes = [IsAdminOrManager]

    def get_permissions(self):
        if self.action in ("create", "reset_password"):
            return [IsAdmin()]
        return super().get_permissions()

    @extend_schema(
        description="ADMIN only. Reset a STAFF or MANAGER password and revoke their refresh tokens.",
        request=AdminPasswordResetSerializer,
        responses={
            200: PasswordResetResponseSerializer,
            400: OpenApiResponse(description="Invalid new_password."),
            401: OpenApiResponse(description="Authentication required."),
            403: OpenApiResponse(description="Unauthorized requester or protected target."),
            404: OpenApiResponse(description="User not found."),
        },
    )
    @action(detail=True, methods=["post"], url_path="reset-password", schema=PasswordResetSchema)
    @transaction.atomic
    def reset_password(self, request, pk=None):
        if request.user.role != User.Roles.ADMIN:
            raise PermissionDenied()
        if not pk.isascii() or not pk.isdecimal() or len(pk) > 19 or int(pk) > 2**63 - 1:
            raise NotFound("User not found.")
        target = User.objects.select_for_update().filter(pk=pk).first()
        if target is None:
            raise NotFound("User not found.")
        if (target.pk == request.user.pk or target.is_superuser
                or target.role not in (User.Roles.STAFF, User.Roles.MANAGER)):
            raise PermissionDenied("Cannot reset the password for this account.")
        data = AdminPasswordResetSerializer(target, data=request.data)
        data.is_valid(raise_exception=True)
        target.set_password(data.validated_data["new_password"])
        save_password_and_revoke_refresh_tokens(target)
        return Response({"message": "Password reset successfully."})

    def get_queryset(self):
        return accessible_users(self.request.user, super().get_queryset())

    def perform_update(self, serializer):
        branches = serializer.validated_data.get("branches")
        if branches is not None and not IsAdmin().has_permission(self.request, self):
            raise ValidationError({"branches": "Only administrators can assign branches."})
        serializer.save()

    def get_serializer_class(self):

        if self.action == "create":
            return ManagedUserCreateSerializer

        if self.action in ["update", "partial_update"]:
            return ManagedUserUpdateSerializer
        
        return ManagedUserSerializer

    def create(self, request, *args, **kwargs):

        serializer = self.get_serializer(
            data=request.data
        )

        serializer.is_valid(
            raise_exception=True
        )

        try:
            user = create_managed_user(
                username=serializer.validated_data["username"],
                password=serializer.validated_data["password"],
                role=serializer.validated_data["role"],
                email=serializer.validated_data.get(
                    "email",
                    ""
                ),
                phone=serializer.validated_data.get(
                    "phone"
                ),
            )

        except ValueError as exc:

            return Response(
                {
                    "detail": str(exc)
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        response_serializer = ManagedUserSerializer(
            user
        )

        return Response(
            response_serializer.data,
            status=status.HTTP_201_CREATED,
        )    


class ProfileView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses=ProfileSerializer,
    )
    def get(self, request):
        serializer = ProfileSerializer(request.user)
        return Response(serializer.data)

    @extend_schema(
        request=ProfileSerializer,
        responses={200: ProfileSerializer},
    )
    def patch(self, request):
        serializer = ProfileSerializer(
            request.user,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(serializer.data)



class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=ChangePasswordSerializer,
        responses={
            200: {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string"
                    }
                },
            },
        },
    )
    def post(self, request):
        serializer = ChangePasswordSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)

        request.user.set_password(
            serializer.validated_data["new_password"]
        )
        request.user.save(update_fields=["password"])

        return Response({
            "message": "Password changed successfully. Please log in again."
        })
