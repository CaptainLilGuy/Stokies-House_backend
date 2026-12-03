from datetime import timedelta
from decimal import Decimal
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from users.models import User
from households.models import Household, HouseholdMember
from ..models import Item, InventoryTransaction


class DashboardTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('budi', password='x')
        self.hh = Household.objects.create(name='Budi', created_by=self.user)
        HouseholdMember.objects.create(household=self.hh, user=self.user, role='owner')
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.item = Item.objects.create(name='Telur', unit='kg', household=self.hh)

    def tx(self, change, delta, price=None, **ago):
        t = InventoryTransaction.objects.create(
            item=self.item, household=self.hh, user=self.user,
            change_type=change, quantity_delta=Decimal(delta), unit_price=price)
        when = timezone.now() - timedelta(**ago)
        InventoryTransaction.objects.filter(pk=t.pk).update(
            created_at=when, purchased_on=timezone.localtime(when).date())

    def get(self):
        res = self.client.get('/api/dashboard/')
        self.assertEqual(res.status_code, 200)
        return res.data

    # ── card 3 ──
    def test_price_increase_is_flagged_against_previous_three_average(self):
        for p, d in ((28000, 12), (28200, 8), (28100, 4)):
            self.tx('purchased', '1', price=Decimal(p), days=d)
        self.tx('restocked', '1', price=Decimal(31500), days=1)
        pc = self.get()['price_changes']
        self.assertEqual(len(pc), 1)
        self.assertEqual(pc[0]['baseline_price'], 28100.0)
        self.assertEqual(pc[0]['change_pct'], 12.1)
        self.assertEqual(pc[0]['baseline_count'], 3)

    def test_small_change_is_ignored(self):
        self.tx('purchased', '1', price=Decimal(28000), days=5)
        self.tx('restocked', '1', price=Decimal(29000), days=1)
        self.assertEqual(self.get()['price_changes'], [])

    def test_single_priced_purchase_has_no_baseline(self):
        self.tx('purchased', '1', price=Decimal(28000), days=1)
        self.assertEqual(self.get()['price_changes'], [])

    def test_stale_latest_purchase_is_ignored(self):
        self.tx('purchased', '1', price=Decimal(20000), days=60)
        self.tx('restocked', '1', price=Decimal(30000), days=45)
        self.assertEqual(self.get()['price_changes'], [])

    # ── card 5 (minute offsets keep events inside "this month") ──
    def test_waste_is_valued_at_price_as_of_the_event(self):
        self.tx('purchased', '5', price=Decimal(10000), minutes=30)
        self.tx('wasted', '-2', minutes=20)
        self.tx('restocked', '5', price=Decimal(20000), minutes=10)  # later price must not count
        w = self.get()['waste']['this_month']
        self.assertEqual(w['value'], 20000.0)
        self.assertEqual(w['events'], 1)
        self.assertEqual(w['unvalued_events'], 0)

    def test_waste_without_any_price_is_counted_but_unvalued(self):
        self.tx('purchased', '5', minutes=30)          # no price recorded
        self.tx('wasted', '-1', minutes=20)
        w = self.get()['waste']['this_month']
        self.assertEqual((w['value'], w['events'], w['unvalued_events']), (0.0, 1, 1))

    def test_no_household_returns_empty_payload(self):
        loner = User.objects.create_user('loner', password='x')
        c = APIClient(); c.force_authenticate(loner)
        res = c.get('/api/dashboard/')
        self.assertFalse(res.data['has_household'])
        self.assertEqual(res.data['price_changes'], [])

    def test_late_scanned_old_receipt_does_not_override_last_price(self):
        self.tx('purchased', '1', price=Decimal(30000), days=1)
        InventoryTransaction.objects.create(
            item=self.item, household=self.hh, user=self.user,
            change_type='purchased', quantity_delta=Decimal('1'),
            unit_price=Decimal(20000),
            purchased_on=timezone.localdate() - timedelta(days=60))  # created_at = now
        res = self.client.get('/api/inventory/items/')
        self.assertEqual(Decimal(res.data[0]['last_unit_price']), Decimal('30000.00'))