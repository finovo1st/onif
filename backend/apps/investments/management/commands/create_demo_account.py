"""
Management command to create an isolated demo investor account (and optional
5-level demo referral network) with backdated investment and systematic weekly
ROI + referral income since a specified past date.

Completely isolated from real platform metrics, CompanyWallet, real users, and
SMTP emails via `User.is_demo = True`.
"""
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.core.models import PlatformSettings
from apps.investments.models import Investment, NetworkChoices, Plan
from apps.investments.services import (
    activate_investment,
    distribute_direct_income,
    distribute_roi_for_investment,
    update_user_active_level,
)
from apps.notifications.models import Notification
from apps.referrals.models import ReferralCommission
from apps.support.models import Ticket, TicketReply
from apps.transactions.models import Deposit, Withdrawal
from apps.wallet.models import Wallet, WalletTransaction
from apps.wallet.services import debit_wallet

User = get_user_model()

DOWNLINE_PROFILES = [
    ('Rohan', 'Verma', 'India'),
    ('Priya', 'Nair', 'India'),
    ('Vikram', 'Singh', 'India'),
    ('Ananya', 'Iyer', 'India'),
    ('Kabir', 'Mehta', 'India'),
    ('Sneha', 'Kulkarni', 'India'),
    ('Arjun', 'Reddy', 'India'),
    ('Meera', 'Joshi', 'India'),
    ('Siddharth', 'Gupta', 'India'),
    ('Kavya', 'Desai', 'India'),
    ('Aditya', 'Malhotra', 'India'),
    ('Neha', 'Kapoor', 'India'),
    ('Rahul', 'Chauhan', 'India'),
    ('Pooja', 'Bansal', 'India'),
    ('Karan', 'Bhatia', 'India'),
    ('Divya', 'Menon', 'India'),
]

EMAIL_DOMAINS = ['gmail.com', 'outlook.com', 'yahoo.in']


def _aware_dt(day: date, hour: int = 10, minute: int = 0) -> datetime:
    """Build a timezone-aware datetime for backdating historical records."""
    return timezone.make_aware(datetime.combine(day, time(hour, minute)))


def _unique_username(base: str) -> str:
    """Return a unique username derived from base."""
    clean = ''.join(c for c in base.lower() if c.isalnum() or c == '_')[:20] or 'investor_user'
    candidate = clean
    suffix = 1
    while User.objects.filter(username__iexact=candidate).exists():
        candidate = f"{clean[:16]}_{suffix}"
        suffix += 1
    return candidate


def _unique_email(first_name: str, last_name: str, index: int) -> str:
    """Return a realistic, unique Indian-style email without placeholder keywords."""
    fn = ''.join(c for c in first_name.lower() if c.isalnum())
    ln = ''.join(c for c in last_name.lower() if c.isalnum())
    domain = EMAIL_DOMAINS[index % len(EMAIL_DOMAINS)]
    while True:
        num = uuid.uuid4().int % 9000 + 1000
        candidate = f"{fn}.{ln}{num}@{domain}"
        if not User.objects.filter(email__iexact=candidate).exists():
            return candidate


def _collect_demo_tree_ids(root_user: User) -> list:
    """Collect root_user and all descendant demo user IDs (strictly is_demo=True)."""
    ids = []
    queue = [root_user]
    seen = set()
    while queue:
        current = queue.pop(0)
        if current.id in seen:
            continue
        if not current.is_demo:
            raise CommandError(
                f"Refusing to reset non-demo user '{current.email}' in referral subtree."
            )
        seen.add(current.id)
        ids.append(current.id)
        queue.extend(User.objects.filter(parent=current))
    return ids


def _purge_demo_tree(root_user: User) -> int:
    """Delete an existing demo tree in safe foreign-key order."""
    demo_ids = _collect_demo_tree_ids(root_user)
    ReferralCommission.objects.filter(
        Q(user_id__in=demo_ids) | Q(from_user_id__in=demo_ids)
    ).delete()
    Notification.objects.filter(user_id__in=demo_ids).delete()
    Withdrawal.objects.filter(user_id__in=demo_ids).delete()
    Deposit.objects.filter(user_id__in=demo_ids).delete()
    TicketReply.objects.filter(
        Q(user_id__in=demo_ids) | Q(ticket__user_id__in=demo_ids)
    ).delete()
    Ticket.objects.filter(user_id__in=demo_ids).delete()
    Investment.objects.filter(user_id__in=demo_ids).delete()
    WalletTransaction.objects.filter(wallet__user_id__in=demo_ids).delete()
    Wallet.objects.filter(user_id__in=demo_ids).delete()
    User.objects.filter(id__in=demo_ids, is_demo=True).update(parent=None)
    deleted, _ = User.objects.filter(id__in=demo_ids, is_demo=True).delete()
    return deleted


class Command(BaseCommand):
    help = (
        'Create an isolated demo user (is_demo=True) with backdated investment, '
        'systematic weekly ROI, and optional L1-L5 referral income from a past date.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--email', required=True, help='Login email for the account.')
        parser.add_argument('--password', default='FinovoPass123!', help='Login password (default: FinovoPass123!).')
        parser.add_argument('--username', default='', help='Optional username (auto-derived if omitted).')
        parser.add_argument('--first-name', default='Aarav', help='First name (default: Aarav).')
        parser.add_argument('--last-name', default='Sharma', help='Last name (default: Sharma).')
        parser.add_argument(
            '--start-date',
            required=True,
            help='Historical start date in YYYY-MM-DD format (e.g. 2026-09-01).',
        )
        parser.add_argument(
            '--plan',
            default='',
            help='Plan name or cost (e.g. "Package 3" or "575"). Defaults to the first active plan.',
        )
        parser.add_argument(
            '--with-referrals',
            action='store_true',
            help='Create an isolated L1-L5 demo downline tree for direct and ROI referral income.',
        )
        parser.add_argument(
            '--directs',
            type=int,
            default=10,
            help='Number of L1 direct demo referrals when --with-referrals is set (default: 10).',
        )
        parser.add_argument(
            '--with-withdrawals',
            action='store_true',
            help='Seed 1 historical approved withdrawal from earned demo balance (shorthand for --withdrawals 1).',
        )
        parser.add_argument(
            '--withdrawals',
            type=int,
            default=None,
            help='Exact number of historical approved withdrawals to seed from earned balance (e.g. --withdrawals 3).',
        )
        parser.add_argument(
            '--reset',
            action='store_true',
            help='If a demo user with --email already exists, delete and recreate its demo tree.',
        )

    def _resolve_plan(self, plan_arg: str) -> Plan:
        active_plans = Plan.objects.filter(is_active=True).order_by('cost')
        if not active_plans.exists():
            raise CommandError('No active investment plans exist in the database.')
        if not plan_arg:
            return active_plans.first()

        plan = active_plans.filter(name__iexact=plan_arg.strip()).first()
        if plan:
            return plan
        try:
            cost_val = Decimal(plan_arg.strip())
            plan = active_plans.filter(cost=cost_val).first()
            if plan:
                return plan
        except Exception:
            pass
        available = ', '.join(f"'{p.name}' (${p.cost})" for p in active_plans)
        raise CommandError(f"Plan '{plan_arg}' not found. Available: {available}")

    def _create_demo_user(
        self,
        email: str,
        username: str,
        password: str,
        first_name: str,
        last_name: str,
        country: str,
        joined_date: date,
        parent: User | None = None,
    ) -> User:
        user = User.objects.create_user(
            email=email,
            username=username,
            password=password,
            first_name=first_name,
            last_name=last_name,
            country=country,
            kyc_status=User.KYCStatus.APPROVED,
            is_email_verified=True,
            is_demo=True,
            parent=parent,
        )
        joined_dt = _aware_dt(joined_date, 9, 30)
        User.objects.filter(pk=user.pk).update(created_at=joined_dt, date_joined=joined_dt)
        Wallet.objects.get_or_create(user=user)

        if parent:
            curr = parent
            ancestors = []
            for _ in range(5):
                if curr:
                    ancestors.append(curr.id)
                    curr = curr.parent
                else:
                    break
            if ancestors:
                Wallet.objects.filter(user_id__in=ancestors).update(
                    team_total_members=F('team_total_members') + 1
                )
        return user

    def _snapshot_ids(self, demo_user_ids: list) -> tuple[set, set, set]:
        tx_ids = set(
            WalletTransaction.objects.filter(wallet__user_id__in=demo_user_ids).values_list('id', flat=True)
        )
        comm_ids = set(
            ReferralCommission.objects.filter(user_id__in=demo_user_ids).values_list('id', flat=True)
        )
        notif_ids = set(
            Notification.objects.filter(user_id__in=demo_user_ids).values_list('id', flat=True)
        )
        return tx_ids, comm_ids, notif_ids

    def _backdate_new_records(
        self,
        demo_user_ids: list,
        before: tuple[set, set, set],
        target_dt: datetime,
    ) -> None:
        prev_tx, prev_comm, prev_notif = before
        WalletTransaction.objects.filter(
            wallet__user_id__in=demo_user_ids
        ).exclude(id__in=prev_tx).update(created_at=target_dt)
        ReferralCommission.objects.filter(
            user_id__in=demo_user_ids
        ).exclude(id__in=prev_comm).update(created_at=target_dt)
        Notification.objects.filter(
            user_id__in=demo_user_ids
        ).exclude(id__in=prev_notif).update(created_at=target_dt)

    @transaction.atomic
    def handle(self, *args, **options):
        email = options['email'].strip().lower()
        password = options['password']
        today = timezone.now().date()

        try:
            start_date = date.fromisoformat(options['start_date'].strip())
        except ValueError as exc:
            raise CommandError(f"Invalid --start-date '{options['start_date']}'. Use YYYY-MM-DD.") from exc

        if start_date > today:
            raise CommandError('--start-date cannot be in the future.')

        if options['withdrawals'] is not None:
            if options['withdrawals'] < 0:
                raise CommandError('--withdrawals must be 0 or greater.')
            num_withdrawals = options['withdrawals']
        elif options['with_withdrawals']:
            num_withdrawals = 1
        else:
            num_withdrawals = 0

        existing = User.objects.filter(email__iexact=email).first()
        if existing:
            if not existing.is_demo:
                raise CommandError(
                    f"Account '{existing.email}' is a REAL user (is_demo=False). Aborting."
                )
            if not options['reset']:
                raise CommandError(
                    f"Demo account '{existing.email}' already exists. Pass --reset to recreate it."
                )
            purged = _purge_demo_tree(existing)
            self.stdout.write(self.style.WARNING(f"Purged existing demo tree ({purged} users removed)."))

        root_plan = self._resolve_plan(options['plan'])
        all_plans = list(Plan.objects.filter(is_active=True).order_by('cost'))
        username = options['username'].strip() or _unique_username(email.split('@')[0])
        if User.objects.filter(username__iexact=username).exists():
            raise CommandError(f"Username '{username}' is already taken.")

        # 1. Build demo user(s) and schedule their investment start dates
        root_user = self._create_demo_user(
            email=email,
            username=username,
            password=password,
            first_name=options['first_name'],
            last_name=options['last_name'],
            country='India',
            joined_date=start_date,
            parent=None,
        )

        demo_users = [root_user]
        # List of (user, plan, activation_date)
        scheduled_investments = [(root_user, root_plan, start_date)]

        if options['with_referrals']:
            num_directs = max(1, options['directs'])
            total_span = max(1, (today - start_date).days)

            def _stagger_date(step: int, max_steps: int) -> date:
                offset = min(total_span, max(1, (step * total_span) // max(max_steps + 2, 1)))
                return min(today, start_date + timedelta(days=offset))

            l1_users = []
            for i in range(num_directs):
                fn, ln, country = DOWNLINE_PROFILES[i % len(DOWNLINE_PROFILES)]
                join_d = _stagger_date(i + 1, num_directs + 6)
                u_email = _unique_email(fn, ln, i)
                u_name = _unique_username(f"{fn}_{ln}")
                child = self._create_demo_user(
                    email=u_email,
                    username=u_name,
                    password=password,
                    first_name=fn,
                    last_name=ln,
                    country=country,
                    joined_date=join_d,
                    parent=root_user,
                )
                demo_users.append(child)
                l1_users.append((child, join_d))
                plan_pick = all_plans[i % min(len(all_plans), 4)]
                scheduled_investments.append((child, plan_pick, join_d))

            # Build deeper L2 -> L3 -> L4 -> L5 chain under the first L1 members
            chain_parent, chain_date = l1_users[0]
            for depth in range(2, 6):
                profile_idx = num_directs + depth
                fn, ln, country = DOWNLINE_PROFILES[profile_idx % len(DOWNLINE_PROFILES)]
                join_d = min(today, chain_date + timedelta(days=depth - 1))
                u_email = _unique_email(fn, ln, profile_idx)
                u_name = _unique_username(f"{fn}_{ln}")
                deep_user = self._create_demo_user(
                    email=u_email,
                    username=u_name,
                    password=password,
                    first_name=fn,
                    last_name=ln,
                    country=country,
                    joined_date=join_d,
                    parent=chain_parent,
                )
                demo_users.append(deep_user)
                plan_pick = all_plans[min(depth - 1, len(all_plans) - 1)]
                scheduled_investments.append((deep_user, plan_pick, join_d))
                chain_parent = deep_user
                chain_date = join_d

        demo_user_ids = [u.id for u in demo_users]

        # 2. Replay investment activations and Saturday ROI distributions chronologically
        activations_by_day: dict[date, list[tuple[User, Plan]]] = {}
        for u, p, act_day in scheduled_investments:
            activations_by_day.setdefault(act_day, []).append((u, p))

        active_investments: list[Investment] = []
        roi_cycles_run = 0
        current_day = start_date

        while current_day <= today:
            # 2a. Activate investments scheduled for current_day
            for u, p in activations_by_day.get(current_day, []):
                max_ret = p.max_total_return or (p.trading_capital * p.max_return_factor)
                act_dt = _aware_dt(current_day, 11, 0)
                before = self._snapshot_ids(demo_user_ids)

                inv = Investment.objects.create(
                    user=u,
                    plan=p,
                    cost=p.cost,
                    trading_capital=p.trading_capital,
                    amount=p.cost,
                    max_return=max_ret,
                    status=Investment.Status.DEPOSIT_PENDING,
                    deposit_network=NetworkChoices.BEP20,
                    deposit_txn_hash=f"0x{uuid.uuid4().hex}{uuid.uuid4().hex[:32]}",
                    deposit_sender_address=f"0x{uuid.uuid4().hex}{uuid.uuid4().hex[:8]}",
                    deposit_submitted_at=act_dt,
                )
                activate_investment(inv, admin_user=None)
                Investment.objects.filter(pk=inv.pk).update(
                    created_at=act_dt,
                    approved_at=act_dt,
                    start_date=current_day,
                    deposit_submitted_at=act_dt,
                )
                inv.refresh_from_db()

                distribute_direct_income(inv)
                self._backdate_new_records(demo_user_ids, before, act_dt)
                active_investments.append(inv)

                curr = u.parent
                while curr:
                    update_user_active_level(curr)
                    curr = curr.parent

            # 2b. Run weekly Saturday ROI for all demo investments activated before today
            if current_day.weekday() == 5 and current_day > start_date:
                sat_dt = _aware_dt(current_day, 0, 5)
                for inv in active_investments:
                    inv.refresh_from_db()
                    if inv.status != Investment.Status.ACTIVE or inv.start_date >= current_day:
                        continue
                    before = self._snapshot_ids(demo_user_ids)
                    roi_amt = distribute_roi_for_investment(inv, mode='by_day', as_of_date=current_day)
                    if roi_amt > Decimal('0.00'):
                        roi_cycles_run += 1
                        inv.refresh_from_db(fields=['status'])
                        if inv.status == Investment.Status.COMPLETED:
                            Notification.objects.create(
                                user=inv.user,
                                title='Investment Completed',
                                message=(
                                    f'Your investment of ${inv.amount} has reached its '
                                    f'maximum return of ${inv.max_return}. Congratulations!'
                                ),
                                notification_type=Notification.NotificationType.INVESTMENT,
                                reference_id=str(inv.id),
                            )
                        else:
                            Notification.objects.create(
                                user=inv.user,
                                title='Weekly ROI Credited to Wallet',
                                message=(
                                    f'Your weekly Saturday ROI payout of ${roi_amt} USDT for your '
                                    f'{inv.plan.name} investment has been successfully credited to your wallet balance.'
                                ),
                                notification_type=Notification.NotificationType.INVESTMENT,
                                reference_id=str(inv.id),
                            )
                        self._backdate_new_records(demo_user_ids, before, sat_dt)

            current_day += timedelta(days=1)

        # 3. Optional historical approved withdrawals on the root demo user
        withdrawals_created = 0
        if num_withdrawals > 0:
            root_wallet = Wallet.objects.get(user=root_user)
            try:
                fee_val = Decimal(PlatformSettings.get('PROFIT_WITHDRAWAL_FEE', '1.00'))
            except Exception:
                fee_val = Decimal('1.00')
            try:
                min_wdr = Decimal(PlatformSettings.get('MIN_PROFIT_WITHDRAWAL', '10.00'))
            except Exception:
                min_wdr = Decimal('10.00')

            min_valid = max(min_wdr, fee_val + Decimal('1.00'))
            # Keep ~30% of earned balance in wallet when possible, but allow withdrawing more if needed to hit count
            available = root_wallet.balance
            target_total = (available * Decimal('0.70')).quantize(Decimal('0.01'))
            if target_total < min_valid * num_withdrawals and available >= min_valid * num_withdrawals:
                target_total = available

            span_days = max(1, (today - start_date).days)
            first_wdr_day = min(span_days, max(1, span_days // 4))

            for idx in range(num_withdrawals):
                root_wallet.refresh_from_db()
                remaining_slots = num_withdrawals - idx
                if root_wallet.balance < min_valid:
                    break

                # Allocate evenly from remaining target budget, bounded by [min_valid, root_wallet.balance]
                spent_so_far = available - root_wallet.balance
                remaining_budget = max(min_valid, target_total - spent_so_far)
                chunk = (remaining_budget / Decimal(remaining_slots)).quantize(Decimal('1.00'))
                w_amt = max(min_valid, min(chunk, root_wallet.balance))
                if w_amt < min_valid or w_amt > root_wallet.balance:
                    break

                progress = (idx + 1) / (num_withdrawals + 1)
                w_offset = first_wdr_day + int((span_days - first_wdr_day) * progress)
                w_day = min(today, start_date + timedelta(days=w_offset))
                w_dt = _aware_dt(w_day, 15, (idx * 7) % 60)

                before = self._snapshot_ids(demo_user_ids)
                payout_addr = f"0x{uuid.uuid4().hex}{uuid.uuid4().hex[:8]}"
                debit_wallet(
                    user=root_user,
                    amount=w_amt,
                    category=WalletTransaction.Category.WITHDRAWAL,
                    description=f"PROFIT withdrawal to {payout_addr[:12]}...",
                    reference_id=str(uuid.uuid4()),
                )
                w = Withdrawal.objects.create(
                    user=root_user,
                    amount=w_amt,
                    fee=fee_val,
                    capital_charge=Decimal('0.00'),
                    net_amount=w_amt - fee_val,
                    withdrawal_type=Withdrawal.WithdrawalType.PROFIT,
                    network=NetworkChoices.BEP20,
                    wallet_address=payout_addr,
                    status=Withdrawal.Status.APPROVED,
                    reviewed_at=w_dt,
                    txn_hash=f"0x{uuid.uuid4().hex}{uuid.uuid4().hex[:32]}",
                )
                Withdrawal.objects.filter(pk=w.pk).update(created_at=w_dt)
                self._backdate_new_records(demo_user_ids, before, w_dt)
                withdrawals_created += 1

            if withdrawals_created < num_withdrawals:
                self.stdout.write(
                    self.style.WARNING(
                        f"Created {withdrawals_created} of {num_withdrawals} requested withdrawals "
                        f"(insufficient remaining balance above minimum ${min_valid})."
                    )
                )

        root_user.refresh_from_db()
        root_wallet = Wallet.objects.get(user=root_user)
        self.stdout.write(self.style.SUCCESS('=' * 64))
        self.stdout.write(self.style.SUCCESS('Demo Account Created (Isolated: is_demo=True)'))
        self.stdout.write(self.style.SUCCESS('=' * 64))
        self.stdout.write(f"  Login Email:      {root_user.email}")
        self.stdout.write(f"  Password:         {password}")
        self.stdout.write(f"  Start Date:       {start_date}")
        self.stdout.write(f"  Plan:             {root_plan.name} (${root_plan.cost})")
        self.stdout.write(f"  Demo Tree Size:   {len(demo_users)} users (all is_demo=True)")
        self.stdout.write(f"  ROI Payouts Run:  {roi_cycles_run} Saturday distributions")
        self.stdout.write(f"  Withdrawals:      {withdrawals_created}")
        self.stdout.write(f"  Wallet Balance:   ${root_wallet.balance:.2f}")
        self.stdout.write(f"  Total ROI:        ${root_wallet.total_roi_earned:.2f}")
        self.stdout.write(f"  Direct Income:    ${root_wallet.total_direct_income:.2f}")
        self.stdout.write(f"  Referral ROI:     ${root_wallet.total_referral_income:.2f}")
        self.stdout.write(f"  Total Withdrawn:  ${root_wallet.total_withdrawn:.2f}")
        self.stdout.write(self.style.SUCCESS('=' * 64))
