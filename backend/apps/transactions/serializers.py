from decimal import Decimal
from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework import serializers
from .models import Deposit, Withdrawal, NetworkChoices

ACTIVE_WITHDRAWAL_STATUSES = (
    Withdrawal.Status.PENDING,
    Withdrawal.Status.PROCESSING,
)
PENDING_WITHDRAWAL_ERROR = (
    'You already have a pending withdrawal request. '
    'Please wait for it to be processed before submitting another request.'
)


def user_has_pending_withdrawal(user):
    """Return True if the user already has a PENDING or PROCESSING withdrawal."""
    return Withdrawal.objects.filter(
        user=user,
        status__in=ACTIVE_WITHDRAWAL_STATUSES,
    ).exists()


class DepositSerializer(serializers.ModelSerializer):
    class Meta:
        model = Deposit
        fields = [
            'id', 'amount', 'network', 'sender_wallet_address',
            'txn_hash', 'payment_proof', 'status', 'reviewed_at',
            'notes', 'created_at',
        ]
        read_only_fields = ['id', 'status', 'reviewed_at', 'notes', 'created_at']

    def create(self, validated_data):
        validated_data['user'] = self.context['request'].user
        return super().create(validated_data)


class WithdrawalSerializer(serializers.ModelSerializer):
    otp = serializers.CharField(
        write_only=True,
        required=True,
        error_messages={'required': 'Withdrawal authorization OTP is required.'},
        help_text='One-time authorization code sent to registered email',
    )

    class Meta:
        model = Withdrawal
        fields = [
            'id', 'amount', 'withdrawal_type', 'fee', 'capital_charge', 'net_amount',
            'network', 'wallet_address', 'txn_hash', 'status', 'reviewed_at',
            'notes', 'created_at', 'otp',
        ]
        read_only_fields = [
            'id', 'fee', 'capital_charge', 'net_amount', 'txn_hash',
            'status', 'reviewed_at', 'notes', 'created_at',
        ]

    def validate_wallet_address(self, value):
        cleaned = (value or '').strip()
        if not cleaned:
            raise serializers.ValidationError('Destination wallet address is required.')
        return cleaned

    def validate(self, attrs):
        from apps.core.models import PlatformSettings
        withdrawal_type = attrs.get('withdrawal_type', Withdrawal.WithdrawalType.PROFIT)
        amount = attrs['amount']

        if withdrawal_type == Withdrawal.WithdrawalType.CAPITAL:
            raise serializers.ValidationError(
                {'withdrawal_type': 'Capital withdrawals are temporarily disabled.'}
            )

        min_withdrawal = Decimal(PlatformSettings.get('MIN_PROFIT_WITHDRAWAL', '10.00'))
        fee = Decimal(PlatformSettings.get('PROFIT_WITHDRAWAL_FEE', '1.00'))
        capital_charge = Decimal('0.00')
        if amount < min_withdrawal:
            raise serializers.ValidationError(
                {'amount': f'Minimum withdrawal is ${min_withdrawal}.'}
            )

        net_amount = amount - fee - capital_charge
        if net_amount <= Decimal('0.00'):
            raise serializers.ValidationError({'amount': 'Net amount after fees must be greater than 0.'})

        # Check wallet balance & pending withdrawal
        request = self.context.get('request')
        user = getattr(request, 'user', None)

        if self.instance is None and user and getattr(user, 'is_authenticated', False):
            if user_has_pending_withdrawal(user):
                raise serializers.ValidationError(PENDING_WITHDRAWAL_ERROR)

        from apps.wallet.models import Wallet
        wallet = Wallet.objects.filter(user=user).first() if user and getattr(user, 'is_authenticated', False) else None
        available_balance = wallet.balance if wallet else Decimal('0.00')
        if available_balance < amount:
            raise serializers.ValidationError(
                {'amount': f'Insufficient wallet balance. Available: ${available_balance}'}
            )

        # Verify withdrawal OTP on creation
        if self.instance is None:
            otp = attrs.pop('otp', None)
            from apps.accounts.services import verify_withdrawal_otp
            if not otp:
                raise serializers.ValidationError({'otp': 'Withdrawal authorization OTP is required.'})
            if not user or not verify_withdrawal_otp(user, otp):
                raise serializers.ValidationError({'otp': 'Invalid or expired withdrawal OTP. Please request a new code.'})

        attrs['fee'] = fee
        attrs['capital_charge'] = capital_charge
        attrs['net_amount'] = net_amount
        return attrs

    def create(self, validated_data):
        from apps.wallet.models import Wallet
        validated_data.pop('otp', None)
        user = validated_data.get('user') or self.context['request'].user
        validated_data['user'] = user
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=user.pk)
            if user_has_pending_withdrawal(user):
                raise serializers.ValidationError(PENDING_WITHDRAWAL_ERROR)
            wallet = Wallet.objects.select_for_update().filter(user=user).first()
            available_balance = wallet.balance if wallet else Decimal('0.00')
            if available_balance < validated_data['amount']:
                raise serializers.ValidationError(
                    {'amount': f'Insufficient wallet balance. Available: ${available_balance}'}
                )
            return super().create(validated_data)
