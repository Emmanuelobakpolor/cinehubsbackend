from django.utils import timezone
from datetime import timedelta
from django.conf import settings

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated, IsAdminUser
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.exceptions import TokenError
from django.contrib.auth.models import update_last_login

from .models import User
from .serializers import (
    RegisterSerializer, LoginSerializer, UserProfileSerializer,
    ChangePasswordSerializer, ForgotPasswordSerializer,
    ResetPasswordSerializer, VerifyEmailSerializer,
)

# Lazy imports to avoid circular-import issues at module load time
def _get_stats(user):
    from movies.models import WatchHistory, SavedMovie
    from reviews.models import Review
    return {
        'watched_count': WatchHistory.objects.filter(user=user).count(),
        'saved_count': SavedMovie.objects.filter(user=user).count(),
        'reviews_count': Review.objects.filter(user=user).count(),
    }


def _send_via_resend(to_email, subject, body):
    """Send a transactional email via the Resend API."""
    import resend
    resend.api_key = settings.RESEND_API_KEY
    email = resend.Emails.send({
        'from': settings.RESEND_FROM_EMAIL,
        'to': [to_email],
        'subject': subject,
        'text': body,
    })
    print(f"[EMAIL] Sent via Resend to {to_email} | id: {email.get('id')}")


def _send_via_sendgrid(to_email, subject, body):
    """Send a transactional email via SendGrid HTTP API."""
    import sendgrid
    from sendgrid.helpers.mail import Mail
    sg = sendgrid.SendGridAPIClient(api_key=settings.SENDGRID_API_KEY)
    message = Mail(
        from_email=settings.DEFAULT_FROM_EMAIL,
        to_emails=to_email,
        subject=subject,
        plain_text_content=body,
    )
    response = sg.send(message)
    print(f"[EMAIL] Sent via SendGrid to {to_email} | Status: {response.status_code}")


def _send_via_smtp(to_email, subject, body):
    """Send a transactional email via Django's SMTP backend (e.g. Gmail)."""
    from django.core.mail import send_mail
    send_mail(subject, body, settings.EMAIL_HOST_USER, [to_email], fail_silently=False)
    print(f"[EMAIL] Sent via SMTP ({settings.EMAIL_HOST}) to {to_email}")


def _send_email(to_email, subject, body):
    """Send a transactional email, trying each configured provider in turn.

    EMAIL_PROVIDER is tried first, then the remaining providers as fallbacks.
    Prints to console instead if USE_CONSOLE_EMAIL=True. Raises if every
    configured provider fails.
    """
    if settings.USE_CONSOLE_EMAIL:
        print(f"\n[EMAIL] To: {to_email} | Subject: {subject}\n{body}\n")
        return

    providers = [
        ('resend', settings.RESEND_API_KEY, _send_via_resend),
        ('smtp', settings.EMAIL_HOST_USER and settings.EMAIL_HOST_PASSWORD, _send_via_smtp),
        ('sendgrid', settings.SENDGRID_API_KEY, _send_via_sendgrid),
    ]
    preferred = settings.EMAIL_PROVIDER.lower()
    providers.sort(key=lambda p: p[0] != preferred)

    print(f"[EMAIL] Attempting to send to: {to_email} | Subject: {subject}")
    last_error = None
    for name, api_key, send in providers:
        if not api_key:
            print(f"[EMAIL] Skipping {name}: credentials not set")
            continue
        try:
            send(to_email, subject, body)
            return
        except Exception as e:
            print(f"[EMAIL ERROR] {name}: {repr(e)}")
            last_error = e

    if last_error is not None:
        raise last_error
    raise RuntimeError(
        'No email provider configured '
        '(set RESEND_API_KEY, EMAIL_HOST_USER/EMAIL_HOST_PASSWORD or SENDGRID_API_KEY).'
    )


def send_email_otp(user):
    otp = user.set_email_otp()
    _send_email(
        to_email=user.email,
        subject='Email Verification OTP',
        body=f'Your OTP is: {otp}. It expires in 10 minutes.',
    )



class RegisterView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        if serializer.is_valid():
            user = serializer.save()
            if not user.is_staff:
                import threading
                threading.Thread(target=send_email_otp, args=(user,), daemon=True).start()
            refresh = RefreshToken.for_user(user)
            message = (
                'Registration successful.'
                if user.is_staff
                else 'Registration successful. Check your email for OTP verification.'
            )
            return Response({
                'message': message,
                'access_token': str(refresh.access_token),
                'refresh_token': str(refresh),
            }, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class LoginView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        if serializer.is_valid():
            user = serializer.validated_data['user']
            update_last_login(None, user)
            refresh = RefreshToken.for_user(user)
            return Response({
                'message': 'Login successful',
                'access_token': str(refresh.access_token),
                'refresh_token': str(refresh),
                'is_email_verified': user.is_staff or user.is_email_verified,
            })
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class CreateAdminView(APIView):
    """Create a new admin (staff) account. Open - no auth required."""
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = RegisterSerializer(data={**request.data, 'role': 'admin'})
        if serializer.is_valid():
            user = serializer.save()
            full_name = f"{user.first_name} {user.last_name}".strip() or user.username
            return Response({
                'message': 'Admin account created successfully.',
                'user': {
                    'id': user.id,
                    'email': user.email,
                    'full_name': full_name,
                },
            }, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class DeleteUserView(APIView):
    permission_classes = [IsAdminUser]

    def delete(self, request, user_id):
        try:
            user = User.objects.get(pk=user_id, is_staff=False)
        except User.DoesNotExist:
            return Response({'error': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)
        user.delete()
        return Response({'message': 'User deleted successfully.'}, status=status.HTTP_200_OK)


class AdminVerifyUserView(APIView):
    """Admin-only: mark a user's email as verified (e.g. when their OTP never arrived)."""
    permission_classes = [IsAdminUser]

    def post(self, request, user_id):
        try:
            user = User.objects.get(pk=user_id)
        except User.DoesNotExist:
            return Response({'error': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)
        user.is_email_verified = True
        user.email_otp = None
        user.email_otp_expiry = None
        user.save(update_fields=['is_email_verified', 'email_otp', 'email_otp_expiry'])
        return Response({'message': 'User email marked as verified.', 'is_email_verified': True})


class DashboardStatsView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        from django.db.models import Q, Sum
        from subscriptions.models import UserSubscription
        from movies.models import Movie

        now = timezone.now()
        users = User.objects.filter(is_staff=False)

        def active_since(delta):
            # A user is active if they logged in, opened a movie, or reported
            # watch progress in the window (refresh tokens keep sessions alive,
            # so last_login alone undercounts).
            since = now - delta
            return users.filter(
                Q(last_login__gte=since)
                | Q(playback_sessions__created_at__gte=since)
                | Q(watch_history__watched_at__gte=since)
            ).distinct().count()

        basic_subs = UserSubscription.objects.filter(
            plan__name='BASIC', status='ACTIVE'
        ).count()
        premium_subs = UserSubscription.objects.filter(
            plan__name='PREMIUM', status='ACTIVE'
        ).count()
        start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return Response({
            'total_users': users.count(),
            'new_users_this_month': users.filter(created_at__gte=start_of_month).count(),
            'active_today': active_since(timedelta(days=1)),
            'active_users_7d': active_since(timedelta(days=7)),
            'active_users_30d': active_since(timedelta(days=30)),
            'total_views': Movie.objects.aggregate(t=Sum('views_count'))['t'] or 0,
            'basic_subs': basic_subs,
            'premium_subs': premium_subs,
        })


class AdminLoginView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        if serializer.is_valid():
            user = serializer.validated_data['user']
            if not user.is_staff:
                return Response(
                    {'error': 'You do not have admin access.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            refresh = RefreshToken.for_user(user)
            full_name = f"{user.first_name} {user.last_name}".strip() or user.username
            return Response({
                'message': 'Admin login successful',
                'access_token': str(refresh.access_token),
                'refresh_token': str(refresh),
                'user': {
                    'email': user.email,
                    'full_name': full_name,
                },
            })
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            refresh_token = request.data.get('refresh_token')
            token = RefreshToken(refresh_token)
            token.blacklist()
            return Response({'message': 'Logged out successfully.'})
        except TokenError:
            return Response({'error': 'Invalid or expired token.'}, status=status.HTTP_400_BAD_REQUEST)


class ProfileView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        serializer = UserProfileSerializer(request.user)
        data = serializer.data
        data.update(_get_stats(request.user))
        return Response(data)

    def patch(self, request):
        serializer = UserProfileSerializer(request.user, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            data = serializer.data
            data.update(_get_stats(request.user))
            return Response(data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ProfilePictureView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def patch(self, request):
        if 'profile_picture' not in request.FILES:
            return Response({'error': 'No image file provided.'}, status=status.HTTP_400_BAD_REQUEST)
        import cloudinary.uploader
        try:
            result = cloudinary.uploader.upload(
                request.FILES['profile_picture'],
                resource_type='image',
                folder='profiles',
                timeout=60,
            )
            url = result.get('secure_url')
            if not url:
                raise ValueError('Cloudinary returned no URL')
        except Exception as exc:
            return Response(
                {'error': f'Image upload failed: {exc}'},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        request.user.profile_picture = url
        request.user.save(update_fields=['profile_picture'])
        serializer = UserProfileSerializer(request.user)
        data = serializer.data
        data.update(_get_stats(request.user))
        return Response(data)

    def delete(self, request):
        request.user.profile_picture = None
        request.user.save(update_fields=['profile_picture'])
        return Response({'message': 'Profile picture removed.'})


class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data)
        if serializer.is_valid():
            user = request.user
            if not user.check_password(serializer.validated_data['old_password']):
                return Response({'error': 'Old password is incorrect.'}, status=status.HTTP_400_BAD_REQUEST)
            user.set_password(serializer.validated_data['new_password'])
            user.save()
            return Response({'message': 'Password changed successfully.'})
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class DeleteAccountView(APIView):
    """Self-service account deletion.

    A logged-in user permanently deletes *their own* account. The current
    password must be supplied and verified, so a stolen access token alone is
    not enough to destroy the account. Any outstanding refresh tokens are
    blacklisted so existing sessions can no longer be used.
    """
    permission_classes = [IsAuthenticated]

    def delete(self, request):
        user = request.user

        # Staff/admin accounts are managed separately — never self-deletable here.
        if user.is_staff:
            return Response(
                {'error': 'Admin accounts cannot be deleted from the app.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        password = request.data.get('password')
        if not password:
            return Response(
                {'error': 'Your password is required to delete your account.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not user.check_password(password):
            return Response(
                {'error': 'Password is incorrect.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Best-effort: blacklist every outstanding refresh token for this user
        # so no existing session survives the deletion.
        try:
            from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken
            for outstanding in OutstandingToken.objects.filter(user=user):
                BlacklistedToken.objects.get_or_create(token=outstanding)
        except Exception:
            pass

        user.delete()
        return Response(
            {'message': 'Your account has been permanently deleted.'},
            status=status.HTTP_200_OK,
        )


class AdminAllUsersView(APIView):
    """Admin-only: list all non-staff users with full profile + subscription + purchase stats."""
    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        from subscriptions.models import UserSubscription
        from movies.models import MovieDownload
        from django.db.models import Count, Q, Prefetch

        users = (
            User.objects.filter(is_staff=False)
            .annotate(
                # Only count per-movie paid purchases (amount_paid > 0).
                # Premium "free" downloads have amount_paid=0 and are excluded here.
                movies_bought=Count(
                    'movie_downloads',
                    filter=Q(movie_downloads__amount_paid__gt=0),
                    distinct=True,
                )
            )
            .prefetch_related(
                Prefetch(
                    'subscriptions',
                    queryset=UserSubscription.objects.select_related('plan').order_by('-start_date'),
                    to_attr='_subs',
                )
            )
            .order_by('-date_joined')
        )

        results = []
        for user in users:
            sub = user._subs[0] if user._subs else None
            full_name = f"{user.first_name} {user.last_name}".strip() or user.username
            results.append({
                'id': user.id,
                'full_name': full_name,
                'username': user.username,
                'email': user.email,
                'phone_number': user.phone_number or '',
                'profile_picture': user.profile_picture or '',
                'is_email_verified': user.is_email_verified,
                'is_active': user.is_active,
                'date_joined': user.date_joined.isoformat(),
                'subscription': {
                    'plan': sub.plan.name,
                    'status': sub.status,
                    'is_active': sub.is_active,
                    'end_date': sub.end_date.isoformat(),
                } if sub else None,
                'movies_bought': user.movies_bought,
            })

        return Response({'count': len(results), 'results': results})


class AdminUpdateAccountView(APIView):
    """Admin-only: change own email and/or password without OTP verification."""
    permission_classes = [IsAuthenticated, IsAdminUser]

    def patch(self, request):
        user = request.user
        new_email = request.data.get('email', '').strip()
        new_password = request.data.get('new_password', '').strip()
        current_password = request.data.get('current_password', '').strip()

        if new_email:
            if User.objects.exclude(pk=user.pk).filter(email=new_email).exists():
                return Response({'error': 'That email is already in use.'}, status=status.HTTP_400_BAD_REQUEST)
            user.email = new_email
            user.username = new_email

        if new_password:
            if not current_password:
                return Response({'error': 'Current password is required to set a new password.'}, status=status.HTTP_400_BAD_REQUEST)
            if not user.check_password(current_password):
                return Response({'error': 'Current password is incorrect.'}, status=status.HTTP_400_BAD_REQUEST)
            if len(new_password) < 6:
                return Response({'error': 'New password must be at least 6 characters.'}, status=status.HTTP_400_BAD_REQUEST)
            user.set_password(new_password)

        user.save()
        return Response({
            'message': 'Account updated successfully.',
            'email': user.email,
        })


class SendEmailOTPView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        # Sent in-request rather than via Celery: Railway only runs the web
        # process, so queued tasks were never picked up and no email went out.
        try:
            send_email_otp(request.user)
        except Exception:
            return Response(
                {'error': 'Could not send the verification email. Please try again shortly.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({'message': 'OTP sent to your email.'})


class VerifyEmailView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = VerifyEmailSerializer(data=request.data)
        if serializer.is_valid():
            user = request.user
            otp = serializer.validated_data['otp']
            if user.email_otp != otp:
                return Response({'error': 'Invalid OTP.'}, status=status.HTTP_400_BAD_REQUEST)
            if user.email_otp_expiry < timezone.now():
                return Response({'error': 'OTP has expired.'}, status=status.HTTP_400_BAD_REQUEST)
            user.is_email_verified = True
            user.email_otp = None
            user.email_otp_expiry = None
            user.save()
            return Response({'message': 'Email verified successfully.'})
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ForgotPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = ForgotPasswordSerializer(data=request.data)
        if serializer.is_valid():
            try:
                user = User.objects.get(email=serializer.validated_data['email'])
                otp = user.set_password_reset_otp()
                _send_email(
                    to_email=user.email,
                    subject='Password Reset OTP',
                    body=f'Your password reset OTP is: {otp}. It expires in 10 minutes.',
                )
            except User.DoesNotExist:
                pass
            return Response({'message': 'If that email exists, an OTP has been sent.'})
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ResetPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = ResetPasswordSerializer(data=request.data)
        if serializer.is_valid():
            try:
                user = User.objects.get(email=serializer.validated_data['email'])
            except User.DoesNotExist:
                return Response({'error': 'Invalid request.'}, status=status.HTTP_400_BAD_REQUEST)
            if user.password_reset_otp != serializer.validated_data['otp']:
                return Response({'error': 'Invalid OTP.'}, status=status.HTTP_400_BAD_REQUEST)
            if user.password_reset_otp_expiry < timezone.now():
                return Response({'error': 'OTP has expired.'}, status=status.HTTP_400_BAD_REQUEST)
            user.set_password(serializer.validated_data['new_password'])
            user.password_reset_otp = None
            user.password_reset_otp_expiry = None
            user.save()
            return Response({'message': 'Password reset successfully.'})
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
