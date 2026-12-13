from decimal import Decimal
from unittest.mock import patch
from datetime import date, timedelta
from django.test import TestCase
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.investments.models import Plan, Investment
from apps.investments.services import (
    distribute_direct_income,
    distribute_roi_for_investment,
    update_user_active_level,
)
from apps.wallet.models import Wallet, WalletTransaction
from apps.referrals.models import ReferralCommission
from apps.core.models import PlatformSettings

User = get_user_model()


def make_user(email, username, parent=None):
    u = User.objects.create_user(email=email, username=username, password='Pass123!')
    u.parent = parent
    u.save(update_fields=['parent'])
    Wallet.objects.get_or_create(user=u)
    return u


def make_active_investment(user, plan, cost=None):
    cost_val = Decimal(cost) if cost is not None else plan.cost
    trading_cap = plan.trading_capital
    max_ret = plan.max_total_return if plan.max_total_return else (trading_cap * plan.max_return_factor)
    inv = Investment.objects.create(
        user=user,
        plan=plan,
        cost=cost_val,
        trading_capital=trading_cap,
        amount=cost_val,
        max_return=max_ret,
        status=Investment.Status.ACTIVE,
        start_date=timezone.now().date(),
    )
    return inv


class WalletServiceTests(TestCase):
    def setUp(self):
        self.user = make_user('wallet@test.com', 'walletuser')

    def test_credit_wallet(self):
        from apps.wallet.services import credit_wallet
        tx = credit_wallet(
            self.user, Decimal('100.00'),
            WalletTransaction.Category.DEPOSIT, 'Test deposit'
        )
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance, Decimal('100.00'))
        self.assertEqual(tx.balance_before, Decimal('0.00'))
        self.assertEqual(tx.balance_after, Decimal('100.00'))
        self.assertEqual(tx.transaction_type, WalletTransaction.TransactionType.CREDIT)

    def test_debit_wallet(self):
        from apps.wallet.services import credit_wallet, debit_wallet
        credit_wallet(self.user, Decimal('200.00'), WalletTransaction.Category.DEPOSIT)
        tx = debit_wallet(
            self.user, Decimal('50.00'), WalletTransaction.Category.WITHDRAWAL
        )
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.balance, Decimal('150.00'))

    def test_debit_insufficient_balance_raises(self):
        from apps.wallet.services import debit_wallet
        with self.assertRaises(ValueError):
            debit_wallet(self.user, Decimal('999.00'), WalletTransaction.Category.WITHDRAWAL)


class DirectIncomeTests(TestCase):
    def setUp(self):
        self.plan = Plan.objects.create(
            name='Test Plan',
            cost=Decimal('120.00'),
            trading_capital=Decimal('5000.00'),
            max_return_factor=Decimal('350.00'),
            weekly_roi_rate=Decimal('1.5'),
        )
        # Build a 3-level chain
        self.level1 = make_user('l1@test.com', 'l1')  # top sponsor
        self.level2 = make_user('l2@test.com', 'l2', parent=self.level1)
        self.investor = make_user('inv@test.com', 'inv', parent=self.level2)

        # Give level1 and level2 an active investment so they have active directs
        make_active_investment(self.level2, self.plan)  # level1 has 1 active direct

    def test_direct_income_distributed_to_eligible_sponsor(self):
        # level2 has investor as direct child, and investor creates investment
        investment = make_active_investment(self.investor, self.plan, '120.00')

        commissions = distribute_direct_income(investment)
        # level2 has 1 active direct (investor). Level 1 threshold = 0 directs.
        # So level2 will receive Level 1 direct income from this investment.
        self.assertEqual(len(commissions), 1)
        self.assertEqual(commissions[0].amount, Decimal('100.00'))

    def test_direct_income_with_eligible_sponsor(self):
        # Add a second direct child to level2
        extra_user = make_user('extra@test.com', 'extra', parent=self.level2)
        make_active_investment(extra_user, self.plan)

        investment = make_active_investment(self.investor, self.plan, '120.00')
        commissions = distribute_direct_income(investment)

        # level2 now has 2 active directs (extra_user + investor) → unlocks Level 2
        # But this investment is on level 1 relative to them, so they get 1 commission.
        self.assertEqual(len(commissions), 1)

        # Check commission amount: 2% of 5000 = 100.00
        self.assertEqual(commissions[0].amount, Decimal('100.00'))
        self.assertEqual(commissions[0].user, self.level2)
        self.assertEqual(commissions[0].commission_type, ReferralCommission.CommissionType.DIRECT)


class ROIDistributionTests(TestCase):
    def setUp(self):
        self.plan = Plan.objects.create(
            name='ROI Plan',
            cost=Decimal('120.00'),
            trading_capital=Decimal('120.00'),
            max_return_factor=Decimal('3.00'),
            max_total_return=Decimal('350.00'),
            weekly_roi_rate=Decimal('10.00'),  # 10% for easy math
        )
        self.investor = make_user('roi@test.com', 'roiuser')
        self.investment = make_active_investment(self.investor, self.plan)

    @patch('apps.investments.services._get_profit_days')
    def test_roi_credited_to_wallet(self, mock_profit_days):
        mock_profit_days.return_value = 5  # 5 profit days (full week)
        roi = distribute_roi_for_investment(self.investment)
        # 10% of 120 = 12.00
        self.assertEqual(roi, Decimal('12.00'))
        wallet = Wallet.objects.get(user=self.investor)
        self.assertEqual(wallet.balance, Decimal('12.00'))
        self.assertEqual(wallet.total_roi_earned, Decimal('12.00'))

    @patch('apps.investments.services._get_profit_days')
    def test_investment_marked_completed_when_max_return_reached(self, mock_profit_days):
        mock_profit_days.return_value = 5
        # Set total_credited close to max_return so next ROI tips it over
        self.investment.total_credited = Decimal('345.00')
        self.investment.save()

        roi = distribute_roi_for_investment(self.investment)
        # Remaining = 350 - 345 = 5. ROI calc = 12.00 but capped at 5.
        self.assertEqual(roi, Decimal('5.00'))

        self.investment.refresh_from_db()
        self.assertEqual(self.investment.status, Investment.Status.COMPLETED)

    @patch('apps.investments.services._get_profit_days')
    def test_completed_investment_skipped(self, mock_profit_days):
        mock_profit_days.return_value = 5
        self.investment.status = Investment.Status.COMPLETED
        self.investment.save()
        roi = distribute_roi_for_investment(self.investment)
        self.assertEqual(roi, Decimal('0.00'))

    def test_single_referral_earns_direct_income_but_roi_is_blocked_until_two_directs(self):
        # Sponsor has 1 active investment
        sponsor = make_user('single_sponsor@test.com', 'single_sponsor')
        sponsor_inv = make_active_investment(sponsor, self.plan)

        # 1. Sponsor refers 1 user (investor)
        self.investor.parent = sponsor
        self.investor.save(update_fields=['parent'])

        # Direct income IS earned on 1 referral (Level 1 requires 0 directs)
        dir_commissions = distribute_direct_income(self.investment)
        self.assertEqual(len(dir_commissions), 1)
        self.assertEqual(dir_commissions[0].commission_type, ReferralCommission.CommissionType.DIRECT)
        self.assertEqual(dir_commissions[0].user, sponsor)

        # Weekly ROI commission is BLOCKED because sponsor has only 1 direct (Level 1 ROI requires 2 directs)
        distribute_roi_for_investment(self.investment, mode='full_week')
        roi_comm = ReferralCommission.objects.filter(user=sponsor, commission_type=ReferralCommission.CommissionType.ROI).first()
        self.assertIsNone(roi_comm)  # Blocked!

        # 2. Sponsor refers a 2nd user with active investment
        child2 = make_user('single_child2@test.com', 'single_child2', parent=sponsor)
        make_active_investment(child2, self.plan)

        # Sponsor now has 2 active directs -> Level 1 ROI is now UNLOCKED!
        # Reset investment total_credited so it can earn ROI again
        self.investment.total_credited = Decimal('0.00')
        self.investment.status = Investment.Status.ACTIVE
        self.investment.save()

        distribute_roi_for_investment(self.investment, mode='full_week')
        roi_comm_unlocked = ReferralCommission.objects.filter(user=sponsor, commission_type=ReferralCommission.CommissionType.ROI).first()
        self.assertIsNotNone(roi_comm_unlocked)  # Unlocked!
        self.assertEqual(roi_comm_unlocked.amount, Decimal('2.25'))  # 18.75% of $12.00 ROI

    @patch('apps.investments.services._get_profit_days')
    def test_roi_commission_distributed_to_eligible_sponsor_at_default_rate(self, mock_profit_days):
        mock_profit_days.return_value = 5
        # Create sponsor with an active plan and 2 active directs (meeting Level 1)
        sponsor = make_user('roisponsor@test.com', 'roisponsor')
        sponsor_inv = make_active_investment(sponsor, self.plan)

        # Set investor's parent to sponsor
        self.investor.parent = sponsor
        self.investor.save(update_fields=['parent'])

        # Add second child to sponsor to fulfill Level 1 unlock (>= 2 active directs)
        child2 = make_user('child2@test.com', 'child2', parent=sponsor)
        make_active_investment(child2, self.plan)

        # Distribute ROI for investor ($12.00 ROI)
        roi = distribute_roi_for_investment(self.investment)
        self.assertEqual(roi, Decimal('12.00'))

        # Sponsor should receive 18.75% of $12.00 = $2.25
        comm = ReferralCommission.objects.filter(user=sponsor, commission_type=ReferralCommission.CommissionType.ROI).first()
        self.assertIsNotNone(comm)
        self.assertEqual(comm.amount, Decimal('2.25'))
        self.assertEqual(comm.level, 1)

        # Verify sponsor's oldest active investment plan progress (total_credited) was updated
        sponsor_inv.refresh_from_db()
        self.assertEqual(sponsor_inv.total_credited, Decimal('2.25'))
        # Ensure last_roi_date on sponsor's investment was NOT modified by downline commission
        self.assertIsNone(sponsor_inv.last_roi_date)

    def test_downline_roi_commission_full_week_updates_sponsor_plan_progress(self):
        # Create sponsor with an active plan and 2 active directs
        sponsor = make_user('fw_sponsor@test.com', 'fw_sponsor')
        sponsor_inv = make_active_investment(sponsor, self.plan)

        self.investor.parent = sponsor
        self.investor.save(update_fields=['parent'])

        child2 = make_user('fw_child2@test.com', 'fw_child2', parent=sponsor)
        make_active_investment(child2, self.plan)

        # Distribute full week ROI (10% of 120 = $12.00)
        roi = distribute_roi_for_investment(self.investment, mode='full_week')
        self.assertEqual(roi, Decimal('12.00'))

        # Sponsor gets 18.75% = $2.25 added to their oldest investment plan progress
        sponsor_inv.refresh_from_db()
        self.assertEqual(sponsor_inv.total_credited, Decimal('2.25'))
        sponsor.wallet.refresh_from_db()
        self.assertEqual(sponsor.wallet.balance, Decimal('2.25'))

    def test_downline_roi_commission_spills_over_and_completes_plan(self):
        # Create sponsor with an investment close to max_return ($350)
        sponsor = make_user('spill_sponsor@test.com', 'spill_sponsor')
        sponsor_inv1 = make_active_investment(sponsor, self.plan)
        sponsor_inv1.total_credited = Decimal('348.00')  # Remaining capacity = $2.00
        sponsor_inv1.save()

        sponsor_inv2 = make_active_investment(sponsor, self.plan)

        self.investor.parent = sponsor
        self.investor.save(update_fields=['parent'])

        child2 = make_user('spill_child2@test.com', 'spill_child2', parent=sponsor)
        make_active_investment(child2, self.plan)

        # Downline ROI of $12.00 -> 18.75% commission = $2.25
        # $2.00 should fill and complete sponsor_inv1, $0.25 spills over into sponsor_inv2
        roi = distribute_roi_for_investment(self.investment, mode='full_week')
        self.assertEqual(roi, Decimal('12.00'))

        sponsor_inv1.refresh_from_db()
        self.assertEqual(sponsor_inv1.total_credited, Decimal('350.00'))
        self.assertEqual(sponsor_inv1.status, Investment.Status.COMPLETED)
        sponsor_inv2.refresh_from_db()
        self.assertEqual(sponsor_inv2.total_credited, Decimal('0.25'))
        self.assertEqual(sponsor_inv2.status, Investment.Status.ACTIVE)

        sponsor.wallet.refresh_from_db()
        self.assertEqual(sponsor.wallet.balance, Decimal('2.25'))

    @patch('apps.investments.services._get_profit_days')
    def test_prorated_roi(self, mock_profit_days):
        # Joined mid-week, got 3 profit days
        mock_profit_days.return_value = 3
        roi = distribute_roi_for_investment(self.investment)
        # Full week ROI = 12.00. 3 days = 12.00 * (3/5) = 7.20
        self.assertEqual(roi, Decimal('7.20'))

    def test_get_profit_days_helper(self):
        from apps.investments.services import _get_profit_days
        # Wed Oct 4 to Sat Oct 7
        d1 = date(2023, 10, 4)
        d2 = date(2023, 10, 7)
        self.assertEqual(_get_profit_days(d1, d2), 3) # Wed, Thu, Fri
        
        # Sun Oct 1 to Sat Oct 7
        d3 = date(2023, 10, 1)
        self.assertEqual(_get_profit_days(d3, d2), 5) # Mon-Fri


class ActiveLevelTests(TestCase):
    def setUp(self):
        self.plan = Plan.objects.create(
            name='Level Plan',
            cost=Decimal('120.00'),
            trading_capital=Decimal('5000.00'),
            max_return_factor=Decimal('350.00'),
            weekly_roi_rate=Decimal('1.5'),
        )
        self.sponsor = make_user('sponsor@test.com', 'sponsoruser')

    def test_active_level_one_with_no_directs(self):
        level = update_user_active_level(self.sponsor)
        self.assertEqual(level, 1)
        self.assertEqual(self.sponsor.active_level, 1)
        self.assertEqual(self.sponsor.active_roi_level, 0)

    def test_active_level_two_with_two_active_directs(self):
        for i in range(2):
            child = make_user(f'child{i}@test.com', f'child{i}', parent=self.sponsor)
            make_active_investment(child, self.plan)
        level = update_user_active_level(self.sponsor)
        self.assertEqual(level, 2)
        self.assertEqual(self.sponsor.active_level, 2)
        self.assertEqual(self.sponsor.active_roi_level, 1)


class InvestmentTaskTests(TestCase):
    def setUp(self):
        from apps.investments.models import Plan
        self.plan = Plan.objects.create(
            name='Task Plan',
            cost=Decimal('100.00'),
            trading_capital=Decimal('100.00'),
            max_return_factor=Decimal('3.00'),
            max_total_return=Decimal('300.00'),
            weekly_roi_rate=Decimal('10.00'),
        )
        self.user = make_user('taskuser@test.com', 'taskuser')
        self.investment = make_active_investment(self.user, self.plan, '100.00')

    @patch('apps.investments.services._get_profit_days')
    def test_distribute_weekly_roi_task(self, mock_profit_days):
        mock_profit_days.return_value = 5
        from apps.investments.tasks import distribute_weekly_roi_task
        from apps.wallet.models import Wallet

        result = distribute_weekly_roi_task()
        self.assertEqual(result['processed'], 1)
        self.assertEqual(result['completed'], 0)
        self.assertEqual(result['errors'], 0)

        wallet = Wallet.objects.get(user=self.user)
        self.assertEqual(wallet.balance, Decimal('10.00'))

    @patch('apps.investments.services._get_profit_days')
    def test_distribute_weekly_roi_task_partial_days(self, mock_profit_days):
        # 3 profit days: 3 * (10.00 / 5) = $6.00
        mock_profit_days.return_value = 3
        from apps.investments.tasks import distribute_weekly_roi_task
        from apps.wallet.models import Wallet

        result = distribute_weekly_roi_task()
        self.assertEqual(result['processed'], 1)
        self.assertEqual(result['completed'], 0)
        self.assertEqual(result['errors'], 0)

        wallet = Wallet.objects.get(user=self.user)
        self.assertEqual(wallet.balance, Decimal('6.00'))



class InvestmentSerializerTests(TestCase):
    def setUp(self):
        from apps.investments.models import Plan
        self.plan = Plan.objects.create(
            name='Serializer Plan',
            cost=Decimal('100.00'),
            trading_capital=Decimal('100.00'),
            max_return_factor=Decimal('3.00'),
            max_total_return=Decimal('300.00'),
            weekly_roi_rate=Decimal('10.00'),
            is_active=True
        )

    def test_investment_create_validation(self):
        from apps.investments.serializers import InvestmentCreateSerializer
        from rest_framework.test import APIRequestFactory
        
        user = make_user('seruser@test.com', 'seruser')
        user.kyc_status = user.KYCStatus.APPROVED
        user.save()
        
        request = APIRequestFactory().post('/')
        request.user = user

        # Test valid data
        data = {
            'plan': self.plan.id,
            'deposit_network': 'TRC20',
            'deposit_txn_hash': 'hash123'
        }
        serializer = InvestmentCreateSerializer(data=data, context={'request': request})
        self.assertTrue(serializer.is_valid())
        inv = serializer.save()
        self.assertEqual(inv.cost, Decimal('100.00'))
        self.assertEqual(inv.trading_capital, Decimal('100.00'))


from rest_framework.test import APITestCase
from rest_framework import status
from django.urls import reverse

class InvestmentViewTests(APITestCase):
    def setUp(self):
        from apps.investments.models import Plan
        self.user = make_user('viewuser@test.com', 'viewuser')
        self.user.kyc_status = self.user.KYCStatus.APPROVED
        self.user.save()
        self.client.force_authenticate(user=self.user)
        
        self.plan = Plan.objects.create(
            name='View Plan',
            cost=Decimal('100.00'),
            trading_capital=Decimal('100.00'),
            max_return_factor=Decimal('3.00'),
            max_total_return=Decimal('300.00'),
            weekly_roi_rate=Decimal('10.00'),
            is_active=True
        )

    def test_list_plans(self):
        url = reverse('plan_list')
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(response.data['results']), 1)

    def test_create_investment(self):
        url = reverse('investment_list_create')
        data = {
            'plan': self.plan.id,
            'deposit_network': 'TRC20',
            'deposit_txn_hash': 'txnhash123'
        }
        response = self.client.post(url, data, format='json')
        if response.status_code != 201:
            print("Investment 400 error:", response.data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['cost'], '100.00')
        self.assertEqual(response.data['trading_capital'], '100.00')
        self.assertEqual(response.data['status'], 'DEPOSIT_PENDING')

    def test_admin_delete_plan(self):
        from apps.investments.models import Plan
        self.user.role = self.user.Role.ADMIN
        self.user.is_staff = True
        self.user.save()

        plan_to_del = Plan.objects.create(
            name='Temporary Plan',
            cost=Decimal('50.00'),
            trading_capital=Decimal('50.00'),
            max_return_factor=Decimal('3.00'),
            max_total_return=Decimal('150.00'),
            weekly_roi_rate=Decimal('5.00'),
            is_active=True
        )
        url = reverse('admin_panel:plans_detail', kwargs={'pk': plan_to_del.id})
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(Plan.objects.filter(id=plan_to_del.id).exists())

    def test_admin_delete_plan_with_investments_protected(self):
        from apps.investments.models import Plan
        self.user.role = self.user.Role.ADMIN
        self.user.is_staff = True
        self.user.save()

        # self.plan has an investment created in test_create_investment or let's create one:
        make_active_investment(self.user, self.plan, Decimal('100.00'))
        url = reverse('admin_panel:plans_detail', kwargs={'pk': self.plan.id})
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(Plan.objects.filter(id=self.plan.id).exists())

    def test_admin_trigger_roi_full_week(self):
        self.user.role = self.user.Role.ADMIN
        self.user.is_staff = True
        self.user.save()

        inv = make_active_investment(self.user, self.plan, Decimal('100.00'))
        url = reverse('admin_panel:trigger_roi')
        response = self.client.post(url, {'mode': 'full_week'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['mode'], 'full_week')
        self.assertEqual(response.data['total_roi_distributed'], 10.0)

    @patch('apps.investments.services._get_profit_days')
    def test_admin_trigger_roi_by_day(self, mock_profit_days):
        mock_profit_days.return_value = 2 # 2 days = 2 * (10% / 5) * 100 = $4.00
        self.user.role = self.user.Role.ADMIN
        self.user.is_staff = True
        self.user.save()

        inv = make_active_investment(self.user, self.plan, Decimal('100.00'))
        url = reverse('admin_panel:trigger_roi')
        response = self.client.post(url, {'mode': 'by_day'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['mode'], 'by_day')
        self.assertEqual(response.data['total_roi_distributed'], 4.0)

    def test_undistributed_roi_commissions_credited_to_company_wallet(self):
        from apps.wallet.models import CompanyWallet, CompanyWalletTransaction
        # User has no sponsor -> all 5 levels (5 * 18.75% of $10 ROI = 5 * $1.87 = $9.35) go to company wallet
        company_wallet = CompanyWallet.get_wallet()
        initial_balance = company_wallet.balance

        inv = make_active_investment(self.user, self.plan, Decimal('100.00'))
        distribute_roi_for_investment(inv, mode='full_week')

        company_wallet.refresh_from_db()
        expected_roi_remainder = Decimal('9.35') # 5 * (10.00 * 0.1875 rounded down to 1.87)
        self.assertEqual(company_wallet.balance, initial_balance + expected_roi_remainder)
        self.assertTrue(
            CompanyWalletTransaction.objects.filter(
                wallet=company_wallet,
                category=CompanyWalletTransaction.Category.INVESTMENT_REMAINDER,
                amount=expected_roi_remainder
            ).exists()
        )


class UnlimitedEarningBypassTests(TestCase):
    def setUp(self):
        self.plan = Plan.objects.create(
            name='Test Plan',
            cost=Decimal('100.00'),
            trading_capital=Decimal('1000.00'),
            max_return_factor=Decimal('3.00'),
            max_total_return=Decimal('3000.00'),
            weekly_roi_rate=Decimal('10.00'),
        )
        # Admin account (has role=ADMIN, no active investments)
        self.admin = make_user('admin@finovo.com', 'adminuser')
        self.admin.role = User.Role.ADMIN
        self.admin.save(update_fields=['role'])

        # Custom bypassed account (role=USER, but bypass flag enabled, no active investments)
        self.bypassed_user = make_user('bypassed@finovo.com', 'bypasseduser', parent=self.admin)
        self.bypassed_user.bypass_plan_and_level_requirements = True
        self.bypassed_user.save(update_fields=['bypass_plan_and_level_requirements'])

        # Downline user who will invest
        self.downline = make_user('downline@finovo.com', 'downlineuser', parent=self.bypassed_user)

    def test_admin_and_bypassed_user_earn_direct_income_without_active_plan(self):
        # Downline makes an investment
        investment = make_active_investment(self.downline, self.plan, '100.00')

        # Distribute direct income
        commissions = distribute_direct_income(investment)

        # Both bypassed_user (Level 1) and admin (Level 2) should receive direct commissions
        # Level 1 (2% of $1000 = $20.00) -> bypassed_user
        # Level 2 (2% of $1000 = $20.00) -> admin
        self.assertEqual(len(commissions), 2)

        # Verify commissions in DB
        comm_bypassed = ReferralCommission.objects.filter(user=self.bypassed_user, commission_type=ReferralCommission.CommissionType.DIRECT).first()
        self.assertIsNotNone(comm_bypassed)
        self.assertEqual(comm_bypassed.amount, Decimal('20.00'))
        self.assertEqual(comm_bypassed.level, 1)

        comm_admin = ReferralCommission.objects.filter(user=self.admin, commission_type=ReferralCommission.CommissionType.DIRECT).first()
        self.assertIsNotNone(comm_admin)
        self.assertEqual(comm_admin.amount, Decimal('20.00'))
        self.assertEqual(comm_admin.level, 2)

        # Verify wallet balances were credited directly (since neither has an active investment plan)
        self.bypassed_user.wallet.refresh_from_db()
        self.assertEqual(self.bypassed_user.wallet.balance, Decimal('20.00'))
        self.assertEqual(self.bypassed_user.wallet.total_direct_income, Decimal('20.00'))

        self.admin.wallet.refresh_from_db()
        self.assertEqual(self.admin.wallet.balance, Decimal('20.00'))
        self.assertEqual(self.admin.wallet.total_direct_income, Decimal('20.00'))

    def test_admin_and_bypassed_user_earn_roi_commissions_without_active_plan_and_zero_directs(self):
        # Downline has active investment earning $100.00 weekly ROI (10% of 1000)
        investment = make_active_investment(self.downline, self.plan, '100.00')

        # Neither bypassed_user nor admin have 2+ active directs (bypassed_user has 1, admin has 0 active directs)
        # and neither has an active investment plan.
        distribute_roi_for_investment(investment, mode='full_week')

        # ROI rate = 18.75% of $100.00 = $18.75
        comm_bypassed = ReferralCommission.objects.filter(user=self.bypassed_user, commission_type=ReferralCommission.CommissionType.ROI).first()
        self.assertIsNotNone(comm_bypassed)
        self.assertEqual(comm_bypassed.amount, Decimal('18.75'))

        comm_admin = ReferralCommission.objects.filter(user=self.admin, commission_type=ReferralCommission.CommissionType.ROI).first()
        self.assertIsNotNone(comm_admin)
        self.assertEqual(comm_admin.amount, Decimal('18.75'))

        # Check wallets
        self.bypassed_user.wallet.refresh_from_db()
        self.assertEqual(self.bypassed_user.wallet.balance, Decimal('18.75'))
        self.assertEqual(self.bypassed_user.wallet.total_referral_income, Decimal('18.75'))

        self.admin.wallet.refresh_from_db()
        self.assertEqual(self.admin.wallet.balance, Decimal('18.75'))
        self.assertEqual(self.admin.wallet.total_referral_income, Decimal('18.75'))

    def test_bypassed_user_earns_unlimited_income_beyond_plan_max_return_cap(self):
        # Give bypassed_user a small plan with only $5 remaining capacity
        small_inv = Investment.objects.create(
            user=self.bypassed_user,
            plan=self.plan,
            cost=Decimal('50.00'),
            trading_capital=Decimal('50.00'),
            amount=Decimal('50.00'),
            max_return=Decimal('100.00'),
            total_credited=Decimal('95.00'), # only $5 left
            status=Investment.Status.ACTIVE,
            start_date=timezone.now().date(),
        )

        # Downline investment yields $20 direct income
        inv = make_active_investment(self.downline, self.plan, '100.00')
        distribute_direct_income(inv)

        # Plan gets completed with $5 credit
        small_inv.refresh_from_db()
        self.assertEqual(small_inv.total_credited, Decimal('100.00'))
        self.assertEqual(small_inv.status, Investment.Status.COMPLETED)

        # But the FULL $20 is credited to the bypassed user's wallet without truncation ($5 to plan + $15 overflow to wallet)
        self.bypassed_user.wallet.refresh_from_db()
        self.assertEqual(self.bypassed_user.wallet.balance, Decimal('20.00'))
        self.assertEqual(self.bypassed_user.wallet.total_direct_income, Decimal('20.00'))

    def test_update_active_level_permanently_unlocks_level_5_for_bypassed_users(self):
        update_user_active_level(self.bypassed_user)
        self.bypassed_user.refresh_from_db()
        self.assertEqual(self.bypassed_user.active_level, 5)
        self.assertEqual(self.bypassed_user.active_roi_level, 5)

        update_user_active_level(self.admin)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.active_level, 5)
        self.assertEqual(self.admin.active_roi_level, 5)

    def test_regular_user_without_bypass_requires_active_plan(self):
        # Create regular user without bypass and with NO active plan
        reg_sponsor = make_user('reg_sponsor@finovo.com', 'regsponsor')
        reg_downline = make_user('reg_downline@finovo.com', 'regdownline', parent=reg_sponsor)

        inv = make_active_investment(reg_downline, self.plan, '100.00')
        commissions = distribute_direct_income(inv)

        # Regular sponsor has no active plan -> receives $0 commission
        self.assertEqual(len(commissions), 0)
        reg_sponsor.wallet.refresh_from_db()
        self.assertEqual(reg_sponsor.wallet.balance, Decimal('0.00'))


class DemoAccountIsolationTests(TestCase):
    def setUp(self):
        self.plan = Plan.objects.create(
            name='Starter Package',
            cost=Decimal('120.00'),
            trading_capital=Decimal('100.00'),
            max_return_factor=Decimal('3.00'),
            max_total_return=Decimal('350.00'),
            weekly_roi_rate=Decimal('5.00'),
            is_active=True,
        )

    def test_demo_income_and_roi_do_not_credit_company_wallet_or_send_email(self):
        from django.core import mail
        from django.test import override_settings
        from apps.notifications.models import Notification
        from apps.wallet.models import CompanyWallet
        from apps.investments.tasks import distribute_weekly_roi_task

        company_wallet = CompanyWallet.get_wallet()
        initial_company_bal = company_wallet.balance

        demo_user = make_user('demo_iso@test.com', 'demo_iso')
        demo_user.is_demo = True
        demo_user.save(update_fields=['is_demo'])

        inv = make_active_investment(demo_user, self.plan, '120.00')
        inv.start_date = timezone.now().date() - timedelta(days=14)
        inv.save(update_fields=['start_date'])

        with override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'):
            distribute_direct_income(inv)
            result = distribute_weekly_roi_task()

        self.assertEqual(result['processed'], 0)
        self.assertEqual(result['demo_processed'], 1)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(Notification.objects.filter(user=demo_user).exists())

        company_wallet.refresh_from_db()
        self.assertEqual(company_wallet.balance, initial_company_bal)

        demo_user.wallet.refresh_from_db()
        self.assertGreater(demo_user.wallet.balance, Decimal('0.00'))

    def test_create_demo_account_command_with_referrals_is_isolated(self):
        from datetime import timedelta
        from django.core.management import call_command
        from apps.wallet.models import CompanyWallet

        real_user = make_user('real_user@test.com', 'real_user')
        company_wallet = CompanyWallet.get_wallet()
        initial_company_bal = company_wallet.balance

        start_d = (timezone.now().date() - timedelta(days=30)).isoformat()
        call_command(
            'create_demo_account',
            '--email', 'aarav.sharma@test.com',
            '--start-date', start_d,
            '--plan', 'Starter Package',
            '--with-referrals',
            '--directs', '4',
            '--with-withdrawals',
        )

        demo_lead = User.objects.get(email='aarav.sharma@test.com')
        self.assertTrue(demo_lead.is_demo)
        self.assertIsNone(demo_lead.parent)

        # Ensure generated downlines, hashes, addresses, and descriptions never contain "demo"
        for child in User.objects.filter(is_demo=True).exclude(pk=demo_lead.pk):
            self.assertNotIn('demo', child.email.lower())
            self.assertNotIn('demo', child.username.lower())
            self.assertEqual(child.country, 'India')
        for inv in Investment.objects.filter(user__is_demo=True):
            self.assertNotIn('demo', inv.deposit_txn_hash.lower())
            self.assertNotIn('demo', inv.deposit_sender_address.lower())
        from apps.transactions.models import Withdrawal
        for w in Withdrawal.objects.filter(user__is_demo=True):
            self.assertNotIn('demo', w.wallet_address.lower())
            self.assertNotIn('demo', w.txn_hash.lower())
        for tx in WalletTransaction.objects.filter(wallet__user__is_demo=True):
            self.assertNotIn('demo', tx.description.lower())

        # Real users and CompanyWallet are completely untouched
        self.assertEqual(User.objects.filter(is_demo=False).count(), 1)
        self.assertEqual(User.objects.filter(is_demo=True).count(), 9)  # 1 root + 4 L1 + 4 L2..L5
        company_wallet.refresh_from_db()
        self.assertEqual(company_wallet.balance, initial_company_bal)
        real_user.wallet.refresh_from_db()
        self.assertEqual(real_user.wallet.balance, Decimal('0.00'))

        # Demo lead earned ROI, direct income, and referral ROI
        demo_lead.wallet.refresh_from_db()
        self.assertGreater(demo_lead.wallet.total_roi_earned, Decimal('0.00'))
        self.assertGreater(demo_lead.wallet.total_direct_income, Decimal('0.00'))
        self.assertGreater(demo_lead.wallet.total_referral_income, Decimal('0.00'))
        self.assertGreater(demo_lead.wallet.total_withdrawn, Decimal('0.00'))

    def test_demo_referral_code_rejected_and_demo_tickets_hidden_from_admin(self):
        from rest_framework.test import APIClient
        from apps.accounts.serializers import RegisterSerializer
        from apps.support.models import Ticket

        demo_user = make_user('demo_ref@test.com', 'demo_ref')
        demo_user.is_demo = True
        demo_user.save(update_fields=['is_demo'])

        # 1. Public registration rejects demo user's referral code
        ser = RegisterSerializer(data={
            'email': 'newreal@test.com',
            'username': 'newreal',
            'first_name': 'New',
            'last_name': 'Real',
            'password': 'StrongPassword123!',
            'password2': 'StrongPassword123!',
            'referral_code': demo_user.referral_code,
        })
        self.assertFalse(ser.is_valid())
        self.assertIn('referral_code', ser.errors)

        # 2. Support ticket from demo user is excluded from real admin overview & ticket list
        Ticket.objects.create(user=demo_user, subject='Demo ticket', status=Ticket.Status.OPEN)
        admin = make_user('adm_check@test.com', 'adm_check')
        admin.role = User.Role.ADMIN
        admin.is_staff = True
        admin.save(update_fields=['role', 'is_staff'])

        client = APIClient()
        client.force_authenticate(user=admin)
        ov_res = client.get('/api/v1/admin-panel/overview/')
        self.assertEqual(ov_res.status_code, 200)
        self.assertEqual(ov_res.data['support']['open_tickets'], 0)

        tkt_res = client.get('/api/v1/admin-panel/tickets/?status=all')
        self.assertEqual(tkt_res.status_code, 200)
        self.assertEqual(tkt_res.data['count'], 0)

    def test_create_demo_account_exact_withdrawals_count(self):
        from datetime import timedelta
        from django.core.management import call_command
        from apps.transactions.models import Withdrawal

        start_d = (timezone.now().date() - timedelta(days=45)).isoformat()
        call_command(
            'create_demo_account',
            '--email', 'priya.nair@test.com',
            '--start-date', start_d,
            '--plan', 'Starter Package',
            '--with-referrals',
            '--directs', '4',
            '--withdrawals', '3',
        )

        demo_user = User.objects.get(email='priya.nair@test.com')
        self.assertEqual(Withdrawal.objects.filter(user=demo_user).count(), 3)
        demo_user.wallet.refresh_from_db()
        self.assertGreater(demo_user.wallet.total_withdrawn, Decimal('0.00'))
        self.assertGreaterEqual(demo_user.wallet.balance, Decimal('0.00'))

    def test_django_admin_action_purges_demo_tree_and_protects_real_users(self):
        from datetime import timedelta
        from django.contrib.admin.sites import AdminSite
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.core.management import call_command
        from django.test import RequestFactory
        from apps.accounts.admin import CustomUserAdmin

        real_user = make_user('keep_real@test.com', 'keep_real')
        start_d = (timezone.now().date() - timedelta(days=30)).isoformat()
        call_command(
            'create_demo_account',
            '--email', 'rohan.verma@test.com',
            '--start-date', start_d,
            '--plan', 'Starter Package',
            '--with-referrals',
            '--directs', '3',
            '--withdrawals', '1',
        )

        admin_site = AdminSite()
        user_admin = CustomUserAdmin(User, admin_site)
        factory = RequestFactory()
        req = factory.post('/admin/accounts/user/')
        req.user = real_user
        setattr(req, 'session', 'session')
        setattr(req, '_messages', FallbackStorage(req))

        # 1. Selecting a real user must be refused without deleting anything
        user_admin.purge_selected_demo_users(req, User.objects.filter(pk=real_user.pk))
        self.assertTrue(User.objects.filter(pk=real_user.pk).exists())
        self.assertEqual(User.objects.filter(is_demo=True).count(), 8)

        # 2. Selecting only the root demo user purges the whole demo tree & related rows
        demo_root = User.objects.get(email='rohan.verma@test.com')
        user_admin.purge_selected_demo_users(req, User.objects.filter(pk=demo_root.pk))
        self.assertEqual(User.objects.filter(is_demo=True).count(), 0)
        self.assertEqual(Investment.objects.filter(user__is_demo=True).count(), 0)
        self.assertTrue(User.objects.filter(pk=real_user.pk).exists())

    def test_create_demo_account_multiple_plans_staggered(self):
        from datetime import timedelta
        from django.core.management import call_command
        from apps.transactions.models import Withdrawal

        p5k, _ = Plan.objects.get_or_create(
            name='Package 5',
            defaults={
                'cost': Decimal('5500.00'),
                'trading_capital': Decimal('5000.00'),
                'max_return_factor': Decimal('3.0'),
                'max_total_return': Decimal('16500.00'),
                'weekly_roi_rate': Decimal('2.00'),
                'is_active': True,
            },
        )
        p10k, _ = Plan.objects.get_or_create(
            name='Package 6',
            defaults={
                'cost': Decimal('11000.00'),
                'trading_capital': Decimal('10000.00'),
                'max_return_factor': Decimal('3.0'),
                'max_total_return': Decimal('33000.00'),
                'weekly_roi_rate': Decimal('2.00'),
                'is_active': True,
            },
        )

        start_d = (timezone.now().date() - timedelta(days=180)).isoformat()
        call_command(
            'create_demo_account',
            '--email', 'vikram.patel@test.com',
            '--first-name', 'Vikram',
            '--last-name', 'Patel',
            '--start-date', start_d,
            '--plans', '5k', '10k', '10k',
            '--withdrawals', '4',
        )

        demo_user = User.objects.get(email='vikram.patel@test.com')
        invs = list(Investment.objects.filter(user=demo_user).order_by('start_date', 'created_at'))
        self.assertEqual(len(invs), 3)
        self.assertEqual([i.plan_id for i in invs], [p5k.id, p10k.id, p10k.id])
        self.assertTrue(invs[0].start_date < invs[1].start_date < invs[2].start_date)
        self.assertEqual(Withdrawal.objects.filter(user=demo_user).count(), 4)
        wdr_amounts = list(
            Withdrawal.objects.filter(user=demo_user).order_by('created_at').values_list('amount', flat=True)
        )
        for amt in wdr_amounts:
            self.assertEqual(amt % Decimal('100.00'), Decimal('0.00'))
        self.assertGreater(len(set(wdr_amounts)), 1)
        demo_user.wallet.refresh_from_db()
        self.assertGreater(demo_user.wallet.total_roi_earned, Decimal('0.00'))
        self.assertGreater(demo_user.wallet.total_withdrawn, Decimal('0.00'))


class PendingInvestmentRequestLimitTests(TestCase):
    def setUp(self):
        self.user = make_user('inv_limit@test.com', 'inv_limit')
        self.user.kyc_status = User.KYCStatus.APPROVED
        self.user.save(update_fields=['kyc_status'])
        self.plan = Plan.objects.create(
            name='Starter Package',
            cost=Decimal('120.00'),
            trading_capital=Decimal('100.00'),
            max_return_factor=Decimal('3.0'),
            max_total_return=Decimal('350.00'),
            weekly_roi_rate=Decimal('2.00'),
            is_active=True,
        )

    def test_only_one_pending_investment_request_allowed(self):
        from django.core import mail
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(user=self.user)

        # Initially dashboard flag is False
        dash_res = client.get('/api/v1/dashboard/')
        self.assertEqual(dash_res.status_code, 200)
        self.assertFalse(dash_res.data['has_pending_investment'])

        # 1. First investment request succeeds (DEPOSIT_PENDING)
        res1 = client.post('/api/v1/investments/', {
            'plan': str(self.plan.id),
            'deposit_network': 'BEP20',
            'deposit_txn_hash': '0xabc123pending1',
        }, format='json')
        self.assertEqual(res1.status_code, 201)
        inv1_id = res1.data['id']

        dash_res = client.get('/api/v1/dashboard/')
        self.assertTrue(dash_res.data['has_pending_investment'])

        # 2. Second investment request while DEPOSIT_PENDING is rejected
        mail.outbox.clear()
        res2 = client.post('/api/v1/investments/', {
            'plan': str(self.plan.id),
            'deposit_network': 'TRC20',
            'deposit_txn_hash': '0xabc123pending2',
        }, format='json')
        self.assertEqual(res2.status_code, 400)
        self.assertIn('pending', str(res2.data).lower())
        self.assertEqual(Investment.objects.filter(user=self.user).count(), 1)
        self.assertEqual(len(mail.outbox), 0)

        # 3. Also blocked if status is PENDING
        inv1 = Investment.objects.get(pk=inv1_id)
        inv1.status = Investment.Status.PENDING
        inv1.save(update_fields=['status'])

        res3 = client.post('/api/v1/investments/', {
            'plan': str(self.plan.id),
            'deposit_network': 'BEP20',
            'deposit_txn_hash': '0xabc123pending3',
        }, format='json')
        self.assertEqual(res3.status_code, 400)

        # 4. Once ACTIVE (or REJECTED), user can submit another investment request
        inv1.status = Investment.Status.ACTIVE
        inv1.save(update_fields=['status'])
        self.assertFalse(client.get('/api/v1/dashboard/').data['has_pending_investment'])

        res4 = client.post('/api/v1/investments/', {
            'plan': str(self.plan.id),
            'deposit_network': 'BEP20',
            'deposit_txn_hash': '0xabc123afteractive',
        }, format='json')
        self.assertEqual(res4.status_code, 201)
        self.assertEqual(Investment.objects.filter(user=self.user).count(), 2)

        # 5. Once REJECTED, allowed again
        inv2 = Investment.objects.get(pk=res4.data['id'])
        inv2.status = Investment.Status.REJECTED
        inv2.save(update_fields=['status'])
        self.assertFalse(client.get('/api/v1/dashboard/').data['has_pending_investment'])

        res5 = client.post('/api/v1/investments/', {
            'plan': str(self.plan.id),
            'deposit_network': 'TRC20',
            'deposit_txn_hash': '0xabc123afterreject',
        }, format='json')
        self.assertEqual(res5.status_code, 201)
        self.assertEqual(Investment.objects.filter(user=self.user).count(), 3)

    def test_create_serializer_atomic_guard_blocks_concurrent_pending(self):
        from rest_framework import serializers as drf_serializers
        from rest_framework.test import APIRequestFactory
        from apps.investments.serializers import InvestmentCreateSerializer

        Investment.objects.create(
            user=self.user,
            plan=self.plan,
            cost=self.plan.cost,
            trading_capital=self.plan.trading_capital,
            amount=self.plan.trading_capital,
            max_return=self.plan.max_total_return,
            status=Investment.Status.DEPOSIT_PENDING,
            deposit_network='BEP20',
            deposit_txn_hash='0xexisting',
        )

        request = APIRequestFactory().post('/')
        request.user = self.user
        serializer = InvestmentCreateSerializer(context={'request': request})
        with self.assertRaises(drf_serializers.ValidationError):
            serializer.create({
                'plan': self.plan,
                'deposit_network': 'BEP20',
                'deposit_txn_hash': '0xrace',
            })





