from rest_framework import generics, permissions
from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework import status
from .models import Category, Item, InventoryTransaction, Tag
from .serializers import CategorySerializer, ItemSerializer, InventoryTransactionSerializer, TagSerializer, TransactionHistorySerializer
from households.models import Household
from decimal import Decimal, InvalidOperation
from .parser import parse_items, extract_total, extract_date, strip_header_noise
from .matcher import find_best_match
from .models import Item
from django.db.models import Count, OuterRef, Subquery, F
from django.db.models.functions import Lower
from rest_framework.exceptions import ValidationError
from .parser import parse_receipt_pages
import json, pathlib
from django.conf import settings
from rest_framework.pagination import LimitOffsetPagination
from django.shortcuts import get_object_or_404

MAX_RECEIPT_PAGES = 6

def get_user_household(user):
    return Household.objects.filter(members=user).first()

def parse_price(raw):
    if raw in (None, ''):
        return None
    try:
        price = Decimal(str(raw))
    except InvalidOperation:
        raise ValidationError({'unit_price': 'Masukkan angka yang valid.'})
    if price < 0:
        raise ValidationError({'unit_price': 'Tidak boleh negatif.'})
    return price

def with_last_price(queryset):
    latest = (InventoryTransaction.objects
              .filter(item=OuterRef('pk'), unit_price__isnull=False)
              .order_by('-purchased_on', '-created_at', '-id')
              .values('unit_price')[:1])
    return queryset.annotate(last_unit_price=Subquery(latest)).prefetch_related('tags')

def tags_with_count(household):
    return (Tag.objects.filter(household=household)
            .annotate(item_count=Count('items'))
            .order_by(Lower('name')))

# CRUD Endpoints

class CategoryListCreateView(generics.ListCreateAPIView):
    serializer_class = CategorySerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        household = get_user_household(self.request.user)
        return Category.objects.filter(household=household)

    def perform_create(self, serializer):
        household = get_user_household(self.request.user)
        serializer.save(household=household)

class TagListCreateView(generics.ListCreateAPIView):
    serializer_class = TagSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return tags_with_count(get_user_household(self.request.user))

    def perform_create(self, serializer):
        household = get_user_household(self.request.user)
        if household is None:
            raise ValidationError({'household': 'Bergabung atau buat rumah tangga terlebih dahulu'})
        serializer.save(household=household)

class TagDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = TagSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return tags_with_count(get_user_household(self.request.user))

class CategoryDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = CategorySerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        household = get_user_household(self.request.user)
        return Category.objects.filter(household=household)
    
    def perform_destroy(self, instance):
        print(f"Deleting item: {instance.name}")
        return super().perform_destroy(instance)

class ItemListCreateView(generics.ListCreateAPIView):
    serializer_class = ItemSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        household = get_user_household(self.request.user)
        return with_last_price(
            Item.objects.filter(household=household)
        ).order_by('-updated_at')

    def perform_create(self, serializer):
        household = get_user_household(self.request.user)
        if household is None:
            raise ValidationError({'household': 'Bergabung atau buat rumah tangga terlebih dahulu.'})

        initial_price = parse_price(self.request.data.get('unit_price'))
        source = self.request.data.get('source')
        if source not in InventoryTransaction.Source.values:
            source = InventoryTransaction.Source.MANUAL

        raw_qty = self.request.data.get('quantity')
        try:
            initial_qty = Decimal(str(raw_qty)) if raw_qty is not None else Decimal('0')
        except InvalidOperation:
            initial_qty = Decimal('0')

        with transaction.atomic():
            item = serializer.save(household=household)
            if initial_qty > 0:
                InventoryTransaction.objects.create(
                    item=item,
                    household=household,
                    user=self.request.user,
                    change_type= InventoryTransaction.ChangeType.PURCHASED,
                    quantity_delta=initial_qty,
                    unit_price=initial_price,
                    source=source,
                    note='Initial stock on item creation',
                )
                Item.objects.filter(pk=item.pk).update(
                    quantity=F('quantity') + initial_qty
                )
                item.refresh_from_db(fields=['quantity'])

class ItemDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = ItemSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        household = get_user_household(self.request.user)
        return with_last_price(Item.objects.filter(household=household))
    
    def perform_update(self, serializer):
        print(f"Updating item: {serializer.instance.name}")
        return super().perform_update(serializer)

    def perform_destroy(self, instance):
        print(f"Deleting item: {instance.name}")
        return super().perform_destroy(instance)

class InventoryTransactionListCreateView(generics.ListCreateAPIView):
    serializer_class = InventoryTransactionSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        household = get_user_household(self.request.user)
        return InventoryTransaction.objects.filter(
            household = household
        ).select_related('item')
    
    def perform_create(self, serializer):
        household = get_user_household(self.request.user)
        with transaction.atomic():
            txn = serializer.save(
                household=household,
                user=self.request.user
            )
            Item.objects.filter(pk=txn.item.pk).update(
                quantity = F('quantity') + txn.quantity_delta
            )

class TransactionHistoryPagination(LimitOffsetPagination):
    default_limit = 30
    max_limit = 100

class TransactionHistoryView(generics.ListAPIView):

    serializer_class = TransactionHistorySerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = TransactionHistoryPagination

    def get_queryset(self):
        household = get_user_household(self.request.user)
        if household is None:
            return InventoryTransaction.objects.none()
        qs = (InventoryTransaction.objects.filter(household=household)
              .select_related('item', 'user')
              .order_by('-created_at', '-id'))
        change_type = self.request.query_params.get('change_type')
        if change_type in InventoryTransaction.ChangeType.values:
            qs = qs.filter(change_type=change_type)
        item = self.request.query_params.get('item')
        if item and item.isdigit():
            qs = qs.filter(item=item)
        return qs

#Action / Command Endpoints
class ProcessAutoDecrementsView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        household = get_user_household(request.user)
        now = timezone.now()

        eligible_items = Item.objects.filter(
            household=household,
            auto_decrement_amount__isnull=False,
            auto_decrement_interval_days__isnull=False,
        )

        items_processed = []
        total_transaction_created = 0
        for item_id in eligible_items.values_list('id', flat=True):
            with transaction.atomic():
                # Lock the row for the duration of this item's processing
                item = Item.objects.select_for_update().get(pk=item_id)

                if item.auto_decrement_amount is None or item.auto_decrement_interval_days is None:
                    continue # re-check post-lock in case it changed concurrently
                
                reference_time = item.last_auto_decrement_at or item.created_at
                elapsed_days = (now - reference_time).days

                if elapsed_days <= 0:
                    continue
                
                pending_count = elapsed_days // item.auto_decrement_interval_days

                if pending_count == 0:
                    continue

                created_count = 0
                current_quantity = item.quantity

                for _ in range(pending_count):
                    if current_quantity - item.auto_decrement_amount < 0:
                        break # negative-quantity guard: stop, don't partial-decrement
                
                    InventoryTransaction.objects.create(
                        item=item,
                        household=item.household,
                        quantity_delta=-item.auto_decrement_amount,
                        change_type=InventoryTransaction.ChangeType.CONSUMED,
                        source=InventoryTransaction.Source.AUTO,
                        note='Auto Decrement',
                    )

                    Item.objects.filter(pk=item.pk).update(
                        quantity=F('quantity') - item.auto_decrement_amount
                    )

                    current_quantity -= item.auto_decrement_amount
                    created_count += 1

                if created_count > 0:
                    # last_auto_decrement_at advances by whole intervals actually
                    # consumed, not to `now` — see note below
                    item.last_auto_decrement_at = reference_time + timedelta(
                        days=created_count * item.auto_decrement_interval_days
                    )
                    item.save(update_fields=['last_auto_decrement_at'])

                    total_transaction_created += created_count
                    items_processed.append({
                        'item_id' : item.id,
                        'item_name' : item.name,
                        'transaction_created' : created_count,
                        'capped_by_zero_guard' : created_count < pending_count,
                    })

        return Response({
            'items_processed' : len(items_processed),
            'transactions_created' : total_transaction_created,
            'details' : items_processed,
        }, status=status.HTTP_200_OK)

class ParseReceiptView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        raw_texts = request.data.get('raw_texts')
        # print(repr(raw_texts))
        print("raw_texts type:", type(raw_texts), "| len: ", len(raw_texts) if raw_texts else None)
        if raw_texts is None:
            single = request.data.get('raw_text', '')
            raw_texts = [single] if single else [] 

        if not isinstance(raw_texts, list):
            return Response({'error': 'Format data tidak valid.'}, status=status.HTTP_400_BAD_REQUEST)

        raw_texts = [t for t in raw_texts if isinstance(t, str) and t.strip()]
        if not raw_texts:
            return Response({'error': 'Tidak ada teks yang dikirim.'}, status=status.HTTP_400_BAD_REQUEST)

        if len(raw_texts) > MAX_RECEIPT_PAGES:
            return Response({'error': f'Maksimal {MAX_RECEIPT_PAGES} foto.'}, status=status.HTTP_400_BAD_REQUEST)

        ocr_pages = request.data.get('ocr_pages')
        if not isinstance(ocr_pages, list):
            ocr_pages = None
        items, layout_used, total, date, meta = parse_receipt_pages(raw_texts, ocr_pages)
        # if ocr_pages:
        #     dump_dir = pathlib.Path(settings.BASE_DIR) / 'ocr_dumps'
        #     dump_dir.mkdir(exist_ok=True)
        #     (dump_dir / f"{timezone.now():%Y%m%d_%H%M%S}.json").write_text(
        #         json.dumps({'raw_texts': raw_texts, 'ocr_pages': ocr_pages},
        #                 ensure_ascii=False, indent=1),
        #         encoding='utf-8')

        # items, layout_used, total, date = parse_receipt_pages(raw_texts)

        household = get_user_household(request.user)
        existing_items = list(
            Item.objects.filter(household=household).values('id', 'name')
        )

        for item in items:
            match = find_best_match(item['name'], existing_items)
            item['matched_item_id'] = match['id'] if match else None
            item['matched_item_name'] = match['name'] if match else None
            item['matched_score'] = match['score'] if match else None

        print('layout:', layout_used, '| vendor:', meta.get('vendor'),
        '| items:', len(items), '| date:', date, '| total:', total)
        print('checks:', meta.get('checks'))

        return Response({
            'items': items,
            'layout_detected': layout_used,   # NEW — surface this so Flutter can show a hint if 'unrecognized'
            'total': total,
            'date': date,
            'store_name': None,               # NEW — always None now; user fills this in manually
            'raw_text': '\n\n--- page ---\n\n'.join(raw_texts),
            'page_count': len(raw_texts),
            'meta': meta,
        }, status=status.HTTP_200_OK)


class AdjustItemQuantityView(APIView):
    permission_classes = [IsAuthenticated]

    REASONS = {
        'adjusted': InventoryTransaction.ChangeType.ADJUSTED,
        'consumed': InventoryTransaction.ChangeType.CONSUMED,
        'wasted':   InventoryTransaction.ChangeType.WASTED,
    }

    def post(self, request, pk):
        household = get_user_household(request.user)
        try:
            new_qty = Decimal(str(request.data.get('new_quantity')))
        except InvalidOperation:
            raise ValidationError({'new_quantity': 'Masukkan angka yang valid.'})
        if new_qty < 0:
            raise ValidationError({'new_quantity': 'Tidak boleh negatif.'})

        reason = request.data.get('reason', 'adjusted')
        if reason not in self.REASONS:
            raise ValidationError({'reason': 'Alasan tidak valid.'})

        with transaction.atomic():
            item = get_object_or_404(
                Item.objects.select_for_update(), pk=pk, household=household)
            delta = new_qty - item.quantity
            if delta == 0:
                raise ValidationError({'new_quantity': 'Jumlah tidak berubah.'})
            # a reduction can't be logged as stock-in, and vice versa
            if delta > 0 and reason != 'adjusted':
                raise ValidationError({'reason': 'Penambahan hanya bisa sebagai koreksi.'})

            InventoryTransaction.objects.create(
                item=item, household=household, user=request.user,
                change_type=self.REASONS[reason], quantity_delta=delta,
                source=InventoryTransaction.Source.MANUAL,
                note=request.data.get('note', '')[:255])
            Item.objects.filter(pk=item.pk).update(quantity=F('quantity') + delta)
            item.refresh_from_db(fields=['quantity'])

        return Response({'id': item.id, 'quantity': item.quantity, 'delta': delta})