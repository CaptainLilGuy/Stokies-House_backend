import hashlib
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, F
from django.shortcuts import get_object_or_404
from rest_framework import generics, permissions, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from collections import defaultdict

from expenses.models import Expense
from .models import InventoryTransaction, Item, Receipt
from .serializers import (ReceiptCommitSerializer, ReceiptDetailSerializer,
                          ReceiptSerializer, ReceiptUpdateSerializer, STOCK_IN)
from .views import get_user_household

CT = InventoryTransaction.ChangeType


def receipt_fingerprint(data):
    """Same date + total + lines => same receipt. Store name is excluded: users edit it."""
    lines = sorted((l['name'].strip().lower(), str(l['quantity']), str(l.get('unit_price')))
                   for l in data['items'])
    raw = f"{data['purchased_on']}|{data.get('total')}|{lines}"
    return hashlib.sha256(raw.encode()).hexdigest()

def expense_description(store_name):
    store = (store_name or '').strip()
    return f'Belanja {store}' if store else 'Belanja (struk)'


class ReceiptCommitView(APIView):
    """POST /api/inventory/receipts/commit/ — save a reviewed receipt atomically."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        household = get_user_household(request.user)
        if household is None:
            raise ValidationError({'household': 'Bergabung atau buat rumah tangga terlebih dahulu.'})

        s = ReceiptCommitSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data
        lines = data['items']

        # Household ownership checks for everything the client referenced
        for line in lines:
            cat = line.get('category')
            if cat is not None and cat.household_id != household.id:
                raise ValidationError({'items': f"Kategori untuk \"{line['name']}\" tidak ditemukan."})
        wanted = {l['matched_item_id'] for l in lines if l.get('matched_item_id')}
        matched = {i.id: i for i in Item.objects.filter(household=household, pk__in=wanted)}
        if wanted - matched.keys():
            raise ValidationError({'items': 'Barang yang dicocokkan tidak ditemukan di rumah tanggamu.'})

        fingerprint = receipt_fingerprint(data)
        dup = Receipt.objects.filter(household=household, fingerprint=fingerprint).first()
        if dup:
            return Response({'error': 'Struk ini sudah pernah disimpan.', 'receipt_id': dup.id},
                            status=status.HTTP_409_CONFLICT)

        results = []
        with transaction.atomic():
            receipt = Receipt.objects.create(
                household=household, uploaded_by=request.user,
                store_name=data['store_name'].strip(), purchased_on=data['purchased_on'],
                total=data.get('total'), discount_total=data['discount_total'],
                fingerprint=fingerprint)

            for line in lines:
                qty = line['quantity']
                mid = line.get('matched_item_id')
                if mid:
                    item, change, action = matched[mid], CT.RESTOCKED, 'restocked'
                else:
                    item = Item.objects.create(
                        name=line['name'].strip(), unit=line.get('unit') or 'pcs',
                        category=line.get('category'), household=household)
                    change, action = CT.PURCHASED, 'created'

                InventoryTransaction.objects.create(
                    item=item, household=household, user=request.user, receipt=receipt,
                    change_type=change, quantity_delta=qty,
                    unit_price=line.get('unit_price'), discount=line['discount'],
                    purchased_on=data['purchased_on'],
                    source=InventoryTransaction.Source.OCR, note='From receipt scan')
                Item.objects.filter(pk=item.pk).update(quantity=F('quantity') + qty)
                results.append({'item_id': item.id, 'name': item.name, 'action': action})

            expense_id = None
            if data['create_expense'] and data.get('total') is not None:
                expense = Expense.objects.create(
                    household=household, logged_by=request.user, receipt=receipt,
                    description=expense_description(receipt.store_name),
                    amount=data['total'], date=data['purchased_on'],
                    source=Expense.Source.OCR)
                expense_id = expense.id

        return Response({'receipt_id': receipt.id, 'results': results, 'expense_id': expense_id},
                        status=status.HTTP_201_CREATED)


def _receipts(household):
    return (Receipt.objects.filter(household=household)
            .select_related('uploaded_by').annotate(item_count=Count('transactions')))


class ReceiptListView(generics.ListAPIView):
    serializer_class = ReceiptSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return _receipts(get_user_household(self.request.user))

class ReceiptDetailView(generics.RetrieveUpdateDestroyAPIView):
    """GET / PATCH / DELETE /api/inventory/receipts/<id>/ — any household member."""
    serializer_class = ReceiptDetailSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return (_receipts(get_user_household(self.request.user))
                .prefetch_related('transactions__item'))

    def update(self, request, *args, **kwargs):
        receipt = self.get_object()          # household-scoped: other households get 404
        s = ReceiptUpdateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data

        with transaction.atomic():
            receipt = Receipt.objects.select_for_update().get(pk=receipt.pk)
            txns = {t.id: t for t in
                    InventoryTransaction.objects.select_for_update().filter(receipt=receipt)}
            items = {i.id: i for i in
                     Item.objects.select_for_update().filter(pk__in={t.item_id for t in txns.values()})}
            has_expense = Expense.objects.filter(receipt=receipt).exists()

            new_date = data.get('purchased_on')
            if new_date:
                receipt.purchased_on = new_date
            if 'store_name' in data:
                changes['description'] = expense_description(receipt.store_name)
            if 'total' in data:
                if data['total'] is None and has_expense:
                    raise ValidationError(
                        {'total': 'Total wajib diisi karena struk ini tercatat sebagai pengeluaran.'})
                receipt.total = data['total']

            stock_change = defaultdict(Decimal)
            for ln in data.get('lines', []):
                t = txns.get(ln['id'])
                if t is None:
                    raise ValidationError({'lines': 'Baris tidak ditemukan di struk ini.'})
                if 'quantity' in ln and ln['quantity'] != t.quantity_delta:
                    stock_change[t.item_id] += ln['quantity'] - t.quantity_delta
                    t.quantity_delta = ln['quantity']
                if 'unit_price' in ln:
                    t.unit_price = ln['unit_price']
                if 'discount' in ln:
                    t.discount = ln['discount']
                if t.discount and (t.unit_price is None or t.discount > t.unit_price * t.quantity_delta):
                    raise ValidationError(
                        {'lines': f'Diskon untuk "{items[t.item_id].name}" melebihi harga barang.'})

            for iid, diff in stock_change.items():
                item = items[iid]
                if item.quantity + diff < 0:
                    raise ValidationError({'lines': (
                        f'Stok "{item.name}" tidak cukup untuk mengurangi jumlah '
                        f'(tersisa {item.quantity}).')})
                Item.objects.filter(pk=iid).update(quantity=F('quantity') + diff)

            if new_date:
                for t in txns.values():
                    t.purchased_on = new_date
            InventoryTransaction.objects.bulk_update(
                list(txns.values()), ['quantity_delta', 'unit_price', 'discount', 'purchased_on'])

            receipt.discount_total = sum((t.discount for t in txns.values()), Decimal('0'))
            receipt.save()    # fingerprint is intentionally left unchanged

            changes = {}
            if new_date:
                changes['date'] = new_date
            if 'total' in data and receipt.total is not None:
                changes['amount'] = receipt.total
            if 'store_name' in data:
                changes['description'] = f'Belanja {receipt.store_name}'.strip()
            if changes:
                Expense.objects.filter(receipt=receipt).update(**changes)

        fresh = self.get_queryset().get(pk=receipt.pk)
        return Response(ReceiptDetailSerializer(fresh, context={'request': request}).data)

    def destroy(self, request, *args, **kwargs):
        receipt = self.get_object()
        restore = request.query_params.get('restore_stock', '').lower() in ('1', 'true')

        with transaction.atomic():
            receipt = Receipt.objects.select_for_update().get(pk=receipt.pk)
            txns = list(InventoryTransaction.objects.select_for_update().filter(receipt=receipt))
            Expense.objects.filter(receipt=receipt).delete()

            if restore:
                item_ids = {t.item_id for t in txns}
                items = {i.id: i for i in Item.objects.select_for_update().filter(pk__in=item_ids)}
                removed = defaultdict(Decimal)
                for t in txns:
                    removed[t.item_id] += t.quantity_delta
                for iid, qty in removed.items():
                    if items[iid].quantity - qty < 0:
                        raise ValidationError({'receipt': (
                            f'Stok "{items[iid].name}" sudah terpakai, jadi pembelian ini tidak bisa '
                            f'dibatalkan. Pilih "Hapus struk saja" atau catat dulu penyesuaian stok.')})
                for iid, qty in removed.items():
                    Item.objects.filter(pk=iid).update(quantity=F('quantity') - qty)
                InventoryTransaction.objects.filter(receipt=receipt).delete()
                # items that only existed because of this receipt go with it
                for iid in item_ids:
                    if not InventoryTransaction.objects.filter(item_id=iid).exists():
                        Item.objects.filter(pk=iid).delete()

            receipt.delete()   # without restore, transactions stay (receipt FK -> NULL)

        return Response(status=status.HTTP_204_NO_CONTENT)

class ItemPriceHistoryView(APIView):
    """GET /api/inventory/items/<pk>/price-history/?basis=gross|net&limit=50"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        household = get_user_household(request.user)
        item = get_object_or_404(Item, pk=pk, household=household)
        basis = 'net' if request.query_params.get('basis') == 'net' else 'gross'
        try:
            limit = min(max(int(request.query_params.get('limit', 50)), 1), 200)
        except ValueError:
            limit = 50

        rows = list(InventoryTransaction.objects
                    .filter(item=item, change_type__in=STOCK_IN, unit_price__isnull=False)
                    .select_related('receipt')
                    .order_by('purchased_on', 'created_at', 'id'))   # ascending

        def price(t):
            if basis == 'net' and t.discount and t.quantity_delta > 0:
                return max(t.unit_price - t.discount / t.quantity_delta, Decimal('0'))
            return t.unit_price

        prices = [price(t) for t in rows]
        points = []
        for i, t in enumerate(rows):
            prev = prices[i - 1] if i > 0 else None
            pct = float((prices[i] - prev) / prev * 100) if prev else None
            points.append({
                'transaction_id': t.id,
                'date': t.purchased_on.isoformat(),
                'unit_price': float(t.unit_price),
                'net_unit_price': float(price(t)) if basis == 'net' or t.discount else float(t.unit_price),
                'price': float(prices[i]),               # the value for the chosen basis
                'quantity': float(t.quantity_delta),
                'change_pct': round(pct, 1) if pct is not None else None,   # vs previous purchase
                'receipt_id': t.receipt_id,
                'store_name': t.receipt.store_name if t.receipt_id else None,
                'source': t.source,
                'change_type': t.change_type,
            })

        summary = None
        if prices:
            last, prev = prices[-1], (prices[-2] if len(prices) > 1 else None)
            summary = {
                'count': len(prices),
                'last': float(last),
                'previous': float(prev) if prev is not None else None,
                'change_pct': round(float((last - prev) / prev * 100), 1) if prev else None,
                'min': float(min(prices)), 'max': float(max(prices)),
                'average': float(round(sum(prices) / len(prices), 2)),
            }
        return Response({
            'item_id': item.id, 'name': item.name, 'unit': item.unit,
            'basis': basis, 'summary': summary, 'points': points[-limit:],
        })