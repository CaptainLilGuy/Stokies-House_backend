from datetime import date, timedelta
from decimal import Decimal
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from users.models import User
from households.models import Household, HouseholdMember
from expenses.models import Expense
from ..models import Category, Item, InventoryTransaction, Receipt


class ReceiptTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('budi', password='x')
        self.hh = Household.objects.create(name='Budi', created_by=self.user)
        HouseholdMember.objects.create(household=self.hh, user=self.user, role='owner')
        self.cat = Category.objects.create(name='Minuman', household=self.hh)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.day = (timezone.localdate() - timedelta(days=3)).isoformat()

    def commit(self, **kw):
        body = {'store_name': 'Indomaret', 'purchased_on': self.day, 'total': 8000,
                'create_expense': True,
                'items': [{'name': 'Teh', 'quantity': 2, 'unit_price': 4000, 'category': self.cat.id}], **kw}
        return self.client.post('/api/inventory/receipts/commit/', body, format='json')

    def test_commit_creates_item_txn_expense_and_uses_receipt_date(self):
        res = self.commit()
        self.assertEqual(res.status_code, 201)
        t = InventoryTransaction.objects.get()
        self.assertEqual(t.purchased_on.isoformat(), self.day)
        self.assertEqual(t.receipt_id, res.data['receipt_id'])
        self.assertEqual(Item.objects.get().quantity, Decimal('2.00'))
        self.assertEqual(Expense.objects.get().receipt_id, t.receipt_id)

    def test_same_receipt_twice_is_rejected(self):
        self.commit()
        res = self.commit()
        self.assertEqual(res.status_code, 409)
        self.assertEqual(Receipt.objects.count(), 1)

    def test_matched_item_is_restocked_and_history_shows_change(self):
        item_id = self.client.post('/api/inventory/items/', {
            'name': 'Teh', 'unit': 'pcs', 'quantity': 1, 'unit_price': 4000}, format='json').data['id']
        res = self.commit(
            purchased_on=timezone.localdate().isoformat(),
            items=[{'name': 'Teh', 'quantity': 1, 'unit_price': 5000, 'matched_item_id': item_id}],
            total=5000)
        self.assertEqual(res.status_code, 201)
        h = self.client.get(f'/api/inventory/items/{item_id}/price-history/').data
        self.assertEqual(h['summary']['count'], 2)
        self.assertEqual(h['summary']['change_pct'], 25.0)
        self.assertEqual(h['points'][-1]['store_name'], 'Indomaret')

    def test_cannot_match_other_household_item(self):
        other = User.objects.create_user('siti', password='x')
        hh2 = Household.objects.create(name='S', created_by=other)
        foreign = Item.objects.create(name='X', household=hh2)
        res = self.commit(items=[{'name': 'X', 'quantity': 1, 'unit_price': 1000,
                                  'matched_item_id': foreign.id}])
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Receipt.objects.count(), 0)

    def test_old_receipt_scanned_late_slots_in_chronologically(self):
        item_id = self.client.post('/api/inventory/items/', {
            'name': 'Teh', 'unit': 'pcs', 'quantity': 1, 'unit_price': 4000}, format='json').data['id']
        self.commit(
            items=[{'name': 'Teh', 'quantity': 1, 'unit_price': 5000, 'matched_item_id': item_id}],
            total=5000)   # dated 3 days ago, scanned today
        h = self.client.get(f'/api/inventory/items/{item_id}/price-history/').data
        self.assertEqual([p['price'] for p in h['points']], [5000.0, 4000.0])
        self.assertEqual(h['summary']['change_pct'], -20.0)   # latest (today, 4000) vs previous (5000)