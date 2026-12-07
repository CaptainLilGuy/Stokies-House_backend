from datetime import timedelta
from decimal import Decimal
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from users.models import User
from households.models import Household, HouseholdMember
from expenses.models import Expense
from ..models import Category, Item, InventoryTransaction, Receipt


class ReceiptEditDeleteTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('budi', password='x')
        self.hh = Household.objects.create(name='Budi', created_by=self.user)
        HouseholdMember.objects.create(household=self.hh, user=self.user, role='owner')
        self.cat = Category.objects.create(name='Minuman', household=self.hh)
        self.client = self.api(self.user)
        self.day = (timezone.localdate() - timedelta(days=3)).isoformat()

    def api(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    def commit(self, **kw):
        body = {'store_name': 'Indomaret', 'purchased_on': self.day, 'total': 8000,
                'create_expense': True,
                'items': [{'name': 'Teh', 'quantity': 2, 'unit_price': 4000,
                           'category': self.cat.id}], **kw}
        return self.client.post('/api/inventory/receipts/commit/', body, format='json')

    def url(self, rid):
        return f'/api/inventory/receipts/{rid}/'

    # ── edit ──
    def test_edit_date_total_store_cascade_to_lines_and_expense(self):
        rid = self.commit().data['receipt_id']
        new_day = (timezone.localdate() - timedelta(days=5)).isoformat()
        r = self.client.patch(self.url(rid), {
            'purchased_on': new_day, 'total': 9000, 'store_name': 'Alfamart'}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(InventoryTransaction.objects.get().purchased_on.isoformat(), new_day)
        self.assertEqual(Receipt.objects.get().store_name, 'Alfamart')
        e = Expense.objects.get()
        self.assertEqual((e.date.isoformat(), e.amount, e.description),
                         (new_day, Decimal('9000.00'), 'Belanja Alfamart'))

    def test_edit_price_and_discount_update_history_and_discount_total(self):
        rid = self.commit().data['receipt_id']
        line = InventoryTransaction.objects.get()
        r = self.client.patch(self.url(rid), {
            'lines': [{'id': line.id, 'unit_price': 5000, 'discount': 500}]}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Receipt.objects.get().discount_total, Decimal('500.00'))
        item = Item.objects.get()
        h = self.client.get(f'/api/inventory/items/{item.id}/price-history/').data
        self.assertEqual(h['summary']['last'], 5000.0)

    def test_quantity_edit_adjusts_stock_and_blocks_negative(self):
        rid = self.commit().data['receipt_id']
        item = Item.objects.get()
        self.client.post('/api/inventory/transactions/', {
            'item': item.id, 'change_type': 'consumed', 'quantity_delta': '-1.00'}, format='json')
        line = InventoryTransaction.objects.get(change_type='purchased')

        r = self.client.patch(self.url(rid), {'lines': [{'id': line.id, 'quantity': 1}]}, format='json')
        self.assertEqual(r.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.quantity, Decimal('0.00'))

        r = self.client.patch(self.url(rid), {'lines': [{'id': line.id, 'quantity': 0.5}]}, format='json')
        self.assertEqual(r.status_code, 400)

        r = self.client.patch(self.url(rid), {'lines': [{'id': line.id, 'quantity': 3}]}, format='json')
        self.assertEqual(r.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.quantity, Decimal('2.00'))

    def test_total_cannot_be_cleared_while_expense_exists(self):
        rid = self.commit().data['receipt_id']
        r = self.client.patch(self.url(rid), {'total': None}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_any_household_member_can_edit_and_delete(self):
        member = User.objects.create_user('siti', password='x')
        HouseholdMember.objects.create(household=self.hh, user=member, role='member')
        rid = self.commit().data['receipt_id']
        c = self.api(member)
        self.assertEqual(c.patch(self.url(rid), {'store_name': 'Toko'}, format='json').status_code, 200)
        self.assertEqual(c.delete(self.url(rid)).status_code, 204)

    def test_other_household_gets_404(self):
        rid = self.commit().data['receipt_id']
        other = User.objects.create_user('andi', password='x')
        hh2 = Household.objects.create(name='A', created_by=other)
        HouseholdMember.objects.create(household=hh2, user=other, role='owner')
        c = self.api(other)
        self.assertEqual(c.patch(self.url(rid), {'store_name': 'X'}, format='json').status_code, 404)
        self.assertEqual(c.delete(self.url(rid)).status_code, 404)

    # ── delete ──
    def test_delete_keep_stock(self):
        rid = self.commit().data['receipt_id']
        r = self.client.delete(self.url(rid))
        self.assertEqual(r.status_code, 204)
        self.assertEqual(Receipt.objects.count(), 0)
        self.assertEqual(Expense.objects.count(), 0)
        self.assertEqual(Item.objects.get().quantity, Decimal('2.00'))
        self.assertIsNone(InventoryTransaction.objects.get().receipt_id)

    def test_delete_restore_stock_removes_items_created_by_receipt(self):
        rid = self.commit().data['receipt_id']
        r = self.client.delete(self.url(rid) + '?restore_stock=true')
        self.assertEqual(r.status_code, 204)
        self.assertEqual(Item.objects.count(), 0)
        self.assertEqual(InventoryTransaction.objects.count(), 0)

    def test_delete_restore_stock_keeps_item_with_other_history(self):
        item_id = self.client.post('/api/inventory/items/', {
            'name': 'Teh', 'unit': 'pcs', 'quantity': 1, 'unit_price': 4000}, format='json').data['id']
        rid = self.commit(items=[{'name': 'Teh', 'quantity': 1, 'unit_price': 5000,
                                  'matched_item_id': item_id}], total=5000).data['receipt_id']
        self.assertEqual(Item.objects.get().quantity, Decimal('2.00'))
        self.client.delete(self.url(rid) + '?restore_stock=true')
        item = Item.objects.get()
        self.assertEqual(item.quantity, Decimal('1.00'))
        self.assertEqual(InventoryTransaction.objects.count(), 1)

    def test_delete_restore_blocked_when_stock_already_used(self):
        rid = self.commit().data['receipt_id']
        item = Item.objects.get()
        self.client.post('/api/inventory/transactions/', {
            'item': item.id, 'change_type': 'consumed', 'quantity_delta': '-1.00'}, format='json')
        r = self.client.delete(self.url(rid) + '?restore_stock=true')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(Receipt.objects.count(), 1)      # rolled back
        self.assertEqual(Expense.objects.count(), 1)

    # ── manual expenses ──
    def test_manual_expense_edit_delete_but_receipt_expense_locked(self):
        res = self.client.post('/api/expenses/', {
            'description': 'Parkir', 'amount': 5000, 'date': self.day}, format='json')
        self.assertEqual(res.status_code, 201)
        eid = res.data['id']
        self.assertEqual(self.client.patch(f'/api/expenses/{eid}/', {'amount': 6000}, format='json').status_code, 200)
        self.assertEqual(self.client.delete(f'/api/expenses/{eid}/').status_code, 204)

        linked = self.commit().data['expense_id']
        self.assertEqual(self.client.patch(f'/api/expenses/{linked}/', {'amount': 1}, format='json').status_code, 400)
        self.assertEqual(self.client.delete(f'/api/expenses/{linked}/').status_code, 400)