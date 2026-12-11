from decimal import Decimal
from django.test import TestCase
from django.contrib.auth import get_user_model
from django.core import mail
from apps.transactions.models import Deposit, Withdrawal, NetworkChoices

User = get_user_model()


class TransactionsModelTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='transuser@example.com', username='transuser')

    def test_deposit_creation(self):
        deposit = Deposit.objects.create(
            user=self.user,
            amount=Decimal('500.00'),
            network=NetworkChoices.BEP20,
            txn_hash='0x123abc'
        )
        self.assertEqual(deposit.status, Deposit.Status.PENDING)
        self.assertEqual(deposit.network, NetworkChoices.BEP20)

    def test_withdrawal_creation(self):
        withdrawal = Withdrawal.objects.create(
            user=self.user,
            amount=Decimal('50.00'),
            withdrawal_type=Withdrawal.WithdrawalType.PROFIT,
            fee=Decimal('1.00'),
            capital_charge=Decimal('0.00'),
            net_amount=Decimal('49.00'),
            network=NetworkChoices.TRC20,
            wallet_address='TXYZ123456789'
        )
        self.assertEqual(withdrawal.status, Withdrawal.Status.PENDING)
        self.assertEqual(withdrawal.net_amount, Decimal('49.00'))


class TransactionSerializerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='ser@example.com', username='seruser')
        from apps.core.models import PlatformSettings
        PlatformSettings.objects.update_or_create(key='MIN_WITHDRAWAL', defaults={'value': '10.00'})
        PlatformSettings.objects.update_or_create(key='WITHDRAWAL_FEE', defaults={'value': '1.00'})

    def test_withdrawal_serializer_validation(self):
        from apps.transactions.serializers import WithdrawalSerializer
        from rest_framework.test import APIRequestFactory
        from apps.wallet.services import credit_wallet
        from apps.wallet.models import WalletTransaction
        from apps.accounts.services import send_withdrawal_otp_email
        
        request = APIRequestFactory().post('/')
        request.user = self.user
        
        # Insufficient balance test
        data = {
            'amount': '20.00',
            'withdrawal_type': Withdrawal.WithdrawalType.PROFIT,
            'network': NetworkChoices.TRC20,
            'wallet_address': 'TXYZ123'
        }
        serializer = WithdrawalSerializer(
            data={**data, 'otp': '000000'},
            context={'request': request},
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn('amount', serializer.errors)
        
        # Credit wallet
        credit_wallet(self.user, Decimal('50.00'), WalletTransaction.Category.DEPOSIT)
        
        # Missing OTP test
        serializer = WithdrawalSerializer(data=data, context={'request': request})
        self.assertFalse(serializer.is_valid())
        self.assertIn('otp', serializer.errors)

        # Invalid OTP test
        data['otp'] = '000000'
        serializer = WithdrawalSerializer(data=data, context={'request': request})
        self.assertFalse(serializer.is_valid())
        self.assertIn('otp', serializer.errors)

        # Generate real OTP and test successful validation
        valid_otp = send_withdrawal_otp_email(self.user)
        data['otp'] = valid_otp
        serializer = WithdrawalSerializer(data=data, context={'request': request})
        self.assertTrue(serializer.is_valid())
        self.assertEqual(serializer.validated_data['net_amount'], Decimal('19.00'))


from rest_framework.test import APITestCase
from rest_framework import status
from django.urls import reverse

class TransactionViewTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='view@example.com', username='viewuser')
        self.client.force_authenticate(user=self.user)
        mail.outbox.clear()

    def test_list_deposits(self):
        self.user.is_staff = True
        self.user.save()
        url = reverse('deposit_list')
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_request_withdrawal_otp(self):
        url = reverse('withdrawal_request_otp')
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.withdrawal_otp)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Withdrawal Authorization Code', mail.outbox[0].subject)

    def test_create_withdrawal_without_otp_fails(self):
        from apps.core.models import PlatformSettings
        from apps.wallet.services import credit_wallet
        from apps.wallet.models import WalletTransaction
        
        PlatformSettings.objects.update_or_create(key='MIN_WITHDRAWAL', defaults={'value': '10.00'})
        PlatformSettings.objects.update_or_create(key='WITHDRAWAL_FEE', defaults={'value': '1.00'})
        credit_wallet(self.user, Decimal('50.00'), WalletTransaction.Category.DEPOSIT)
        
        url = reverse('withdrawal_list_create')
        data = {
            'amount': '15.00',
            'withdrawal_type': Withdrawal.WithdrawalType.PROFIT,
            'network': NetworkChoices.TRC20,
            'wallet_address': 'TXYZ123'
        }
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('otp', response.data)

    def test_create_withdrawal_success(self):
        from apps.core.models import PlatformSettings
        from apps.wallet.services import credit_wallet
        from apps.wallet.models import WalletTransaction
        from apps.accounts.services import send_withdrawal_otp_email
        
        PlatformSettings.objects.update_or_create(key='MIN_WITHDRAWAL', defaults={'value': '10.00'})
        PlatformSettings.objects.update_or_create(key='WITHDRAWAL_FEE', defaults={'value': '1.00'})
        credit_wallet(self.user, Decimal('50.00'), WalletTransaction.Category.DEPOSIT)
        
        # Generate OTP
        valid_otp = send_withdrawal_otp_email(self.user)
        mail.outbox.clear()

        url = reverse('withdrawal_list_create')
        data = {
            'amount': '15.00',
            'withdrawal_type': Withdrawal.WithdrawalType.PROFIT,
            'network': NetworkChoices.TRC20,
            'wallet_address': 'TXYZ123',
            'otp': valid_otp,
        }
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify OTP was cleared
        self.user.refresh_from_db()
        self.assertIsNone(self.user.withdrawal_otp)

        # Verify notification email sent
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Withdrawal Request Received', mail.outbox[0].subject)

    def test_create_withdrawal_blocked_while_pending(self):
        from apps.wallet.services import credit_wallet
        from apps.wallet.models import WalletTransaction
        from apps.accounts.services import send_withdrawal_otp_email

        credit_wallet(self.user, Decimal('100.00'), WalletTransaction.Category.DEPOSIT)
        Withdrawal.objects.create(
            user=self.user,
            amount=Decimal('20.00'),
            withdrawal_type=Withdrawal.WithdrawalType.PROFIT,
            fee=Decimal('1.00'),
            capital_charge=Decimal('0.00'),
            net_amount=Decimal('19.00'),
            network=NetworkChoices.TRC20,
            wallet_address='TXYZ123',
            status=Withdrawal.Status.PENDING,
        )

        # OTP request should be blocked while a withdrawal is pending
        mail.outbox.clear()
        otp_url = reverse('withdrawal_request_otp')
        otp_res = self.client.post(otp_url, format='json')
        self.assertEqual(otp_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('pending', otp_res.data['detail'].lower())
        self.assertEqual(len(mail.outbox), 0)

        # Submitting a second withdrawal should fail without consuming a pre-existing OTP
        valid_otp = send_withdrawal_otp_email(self.user)
        mail.outbox.clear()
        url = reverse('withdrawal_list_create')
        data = {
            'amount': '15.00',
            'withdrawal_type': Withdrawal.WithdrawalType.PROFIT,
            'network': NetworkChoices.TRC20,
            'wallet_address': 'TXYZ123',
            'otp': valid_otp,
        }
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('pending', str(response.data).lower())
        self.assertEqual(Withdrawal.objects.filter(user=self.user).count(), 1)
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.withdrawal_otp)

    def test_create_withdrawal_allowed_after_processed(self):
        from apps.wallet.services import credit_wallet
        from apps.wallet.models import WalletTransaction
        from apps.accounts.services import send_withdrawal_otp_email

        credit_wallet(self.user, Decimal('100.00'), WalletTransaction.Category.DEPOSIT)
        Withdrawal.objects.create(
            user=self.user,
            amount=Decimal('20.00'),
            withdrawal_type=Withdrawal.WithdrawalType.PROFIT,
            fee=Decimal('1.00'),
            capital_charge=Decimal('0.00'),
            net_amount=Decimal('19.00'),
            network=NetworkChoices.TRC20,
            wallet_address='TXYZ123',
            status=Withdrawal.Status.APPROVED,
        )

        otp_res = self.client.post(reverse('withdrawal_request_otp'), format='json')
        self.assertEqual(otp_res.status_code, status.HTTP_200_OK)

        valid_otp = send_withdrawal_otp_email(self.user)
        url = reverse('withdrawal_list_create')
        data = {
            'amount': '15.00',
            'withdrawal_type': Withdrawal.WithdrawalType.PROFIT,
            'network': NetworkChoices.TRC20,
            'wallet_address': 'TXYZ123',
            'otp': valid_otp,
        }
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Withdrawal.objects.filter(user=self.user).count(), 2)

    def test_processing_withdrawal_also_blocks_new_requests_and_sets_dashboard_flag(self):
        from apps.wallet.services import credit_wallet
        from apps.wallet.models import WalletTransaction
        from apps.accounts.services import send_withdrawal_otp_email

        credit_wallet(self.user, Decimal('100.00'), WalletTransaction.Category.DEPOSIT)

        # Initially dashboard and wallet report no pending withdrawal
        dash_res = self.client.get('/api/v1/dashboard/')
        self.assertEqual(dash_res.status_code, status.HTTP_200_OK)
        self.assertFalse(dash_res.data['has_pending_withdrawal'])

        wallet_res = self.client.get('/api/v1/wallet/')
        self.assertEqual(wallet_res.status_code, status.HTTP_200_OK)
        self.assertFalse(wallet_res.data['has_pending_withdrawal'])

        wdr = Withdrawal.objects.create(
            user=self.user,
            amount=Decimal('25.00'),
            withdrawal_type=Withdrawal.WithdrawalType.PROFIT,
            fee=Decimal('1.00'),
            capital_charge=Decimal('0.00'),
            net_amount=Decimal('24.00'),
            network=NetworkChoices.TRC20,
            wallet_address='TXYZ123',
            status=Withdrawal.Status.PROCESSING,
        )

        # Dashboard and wallet should now report pending withdrawal
        dash_res = self.client.get('/api/v1/dashboard/')
        self.assertTrue(dash_res.data['has_pending_withdrawal'])
        wallet_res = self.client.get('/api/v1/wallet/')
        self.assertTrue(wallet_res.data['has_pending_withdrawal'])

        # OTP and withdrawal submission should both be rejected
        otp_res = self.client.post(reverse('withdrawal_request_otp'), format='json')
        self.assertEqual(otp_res.status_code, status.HTTP_400_BAD_REQUEST)

        valid_otp = send_withdrawal_otp_email(self.user)
        post_res = self.client.post(reverse('withdrawal_list_create'), {
            'amount': '15.00',
            'withdrawal_type': Withdrawal.WithdrawalType.PROFIT,
            'network': NetworkChoices.TRC20,
            'wallet_address': 'TXYZ123',
            'otp': valid_otp,
        }, format='json')
        self.assertEqual(post_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Once rejected, dashboard/wallet flags reset and new request succeeds
        wdr.status = Withdrawal.Status.REJECTED
        wdr.save(update_fields=['status'])

        self.assertFalse(self.client.get('/api/v1/dashboard/').data['has_pending_withdrawal'])
        self.assertFalse(self.client.get('/api/v1/wallet/').data['has_pending_withdrawal'])

        post_res_2 = self.client.post(reverse('withdrawal_list_create'), {
            'amount': '15.00',
            'withdrawal_type': Withdrawal.WithdrawalType.PROFIT,
            'network': NetworkChoices.TRC20,
            'wallet_address': 'TXYZ123',
            'otp': valid_otp,
        }, format='json')
        self.assertEqual(post_res_2.status_code, status.HTTP_201_CREATED)

    def test_serializer_create_guards_atomic_pending_and_balance(self):
        from rest_framework import serializers as drf_serializers
        from rest_framework.test import APIRequestFactory
        from apps.transactions.serializers import WithdrawalSerializer
        from apps.wallet.services import credit_wallet, debit_wallet
        from apps.wallet.models import WalletTransaction

        credit_wallet(self.user, Decimal('50.00'), WalletTransaction.Category.DEPOSIT)
        request = APIRequestFactory().post('/')
        request.user = self.user
        serializer = WithdrawalSerializer(context={'request': request})

        # Simulate balance drop between validate() and create()
        debit_wallet(self.user, Decimal('45.00'), WalletTransaction.Category.ADJUSTMENT)
        with self.assertRaises(drf_serializers.ValidationError):
            serializer.create({
                'amount': Decimal('20.00'),
                'withdrawal_type': Withdrawal.WithdrawalType.PROFIT,
                'fee': Decimal('1.00'),
                'capital_charge': Decimal('0.00'),
                'net_amount': Decimal('19.00'),
                'network': NetworkChoices.TRC20,
                'wallet_address': 'TXYZ123',
            })

        # Restore balance, then insert a pending withdrawal between validate() and create()
        credit_wallet(self.user, Decimal('45.00'), WalletTransaction.Category.DEPOSIT)
        Withdrawal.objects.create(
            user=self.user,
            amount=Decimal('10.00'),
            withdrawal_type=Withdrawal.WithdrawalType.PROFIT,
            fee=Decimal('1.00'),
            capital_charge=Decimal('0.00'),
            net_amount=Decimal('9.00'),
            network=NetworkChoices.TRC20,
            wallet_address='TXYZ123',
            status=Withdrawal.Status.PENDING,
        )
        with self.assertRaises(drf_serializers.ValidationError):
            serializer.create({
                'amount': Decimal('20.00'),
                'withdrawal_type': Withdrawal.WithdrawalType.PROFIT,
                'fee': Decimal('1.00'),
                'capital_charge': Decimal('0.00'),
                'net_amount': Decimal('19.00'),
                'network': NetworkChoices.TRC20,
                'wallet_address': 'TXYZ123',
            })


class TransactionAdminTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='adminuser@example.com', username='adminuser')
        self.admin = User.objects.create_superuser(email='super@example.com', username='super', password='123')
        mail.outbox.clear()
        
    def test_approve_withdrawal_admin_action(self):
        from apps.transactions.admin import WithdrawalAdmin
        from apps.wallet.services import credit_wallet
        from apps.wallet.models import WalletTransaction
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory
        
        # Setup data
        credit_wallet(self.user, Decimal('100.00'), WalletTransaction.Category.DEPOSIT)
        withdrawal = Withdrawal.objects.create(
            user=self.user,
            amount=Decimal('50.00'),
            withdrawal_type=Withdrawal.WithdrawalType.PROFIT,
            fee=Decimal('1.00'),
            capital_charge=Decimal('0.00'),
            net_amount=Decimal('49.00'),
            network=NetworkChoices.TRC20,
            wallet_address='TXYZ123456789'
        )
        
        admin_obj = WithdrawalAdmin(Withdrawal, AdminSite())
        request = RequestFactory().get('/admin/')
        request.user = self.admin
        from django.contrib.messages.storage.fallback import FallbackStorage
        setattr(request, 'session', 'session')
        messages = FallbackStorage(request)
        setattr(request, '_messages', messages)
        
        # Perform action
        queryset = Withdrawal.objects.filter(id=withdrawal.id)
        admin_obj.approve_withdrawals(request, queryset)
        
        # Verify
        withdrawal.refresh_from_db()
        self.assertEqual(withdrawal.status, Withdrawal.Status.APPROVED)
        
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance, Decimal('50.00'))

        # Verify email notification sent
        self.assertTrue(len(mail.outbox) >= 1)
        self.assertIn('Payout Sent', mail.outbox[-1].subject)
