from rest_framework import serializers
from households.models import Household
from decimal import Decimal
from django.utils import timezone
from .models import Category, Item, InventoryTransaction, Tag, Receipt

STOCK_IN = (InventoryTransaction.ChangeType.PURCHASED, InventoryTransaction.ChangeType.RESTOCKED)

def _household_of(request):
    return Household.objects.filter(members=request.user).first()    

class CategorySerializer(serializers.ModelSerializer): 
    class Meta:
        model = Category
        fields = ['id', 'name', 'household']
        read_only_fields = ['household']

class TagSerializer(serializers.ModelSerializer):
    item_count = serializers.IntegerField(read_only=True)

    class Meta:
        model =  Tag
        fields = ['id', 'name', 'item_count']

    def validate_name(self, value):
        value = ' '.join(value.split())
        if not value:
            raise serializers.ValidationError('Nama tag wajib diisi.')
        household = _household_of(self.context['request'])
        clash = Tag.objects.filter(household=household, name__iexact=value)
        if self.instance is not None:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise serializers.ValidationError('Tag dengan nama ini sudah ada.')
        return value

class TagBriefSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tag
        fields = ['id', 'name']

class ItemSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    # Annotated in the view querysets; absent on create responses (DRF skips it).
    last_unit_price = serializers.DecimalField(
        max_digits=12, decimal_places=2, read_only=True)
    tags = TagBriefSerializer(many=True, read_only=True)
    tag_ids = serializers.PrimaryKeyRelatedField(
        many=True, queryset=Tag.objects.all(), source='tags',
        write_only=True, required=False
    )

    class Meta:
        model = Item
        fields = [
            'id', 'name', 'quantity', 'unit', 'category', 'category_name',
            'tags', 'tag_ids',
            'household', 'expiry_date', 'image', 'notes', 'auto_decrement_amount',
            'auto_decrement_interval_days', 'last_auto_decrement_at',
            'last_unit_price', 'created_at', 'updated_at'
        ]
        read_only_fields = ['household', 'created_at', 'updated_at', 'quantity', 'last_auto_decrement_at']

    def validate_tag_ids(self, tags):
        household = _household_of(self.context['request'])
        if household is None or any(t.household.id != household.id for t in tags):
            raise serializers.ValidationError('Tag tidak ditemukan di rumah tanggamu.')
        return tags

    def validate_category(self, category):
        household = _household_of(self.context['request'])
        if category is not None and (household is None or category.household_id != household.id):
         raise serializers.ValidationError('Kategori tidak ditemukan di rumah tanggamu.')
        return category

class InventoryTransactionSerializer(serializers.ModelSerializer):
    class Meta:
        model = InventoryTransaction
        fields = [
            'id', 'item', 'change_type', 'quantity_delta', 'unit_price', 'discount',
            'purchased_on', 'receipt', 'source', 'note', 'created_at'
        ]
        read_only_fields = ['id', 'created_at', 'receipt']
        extra_kwargs = {
            'unit_price': {'required': False, 'allow_null': True, 'min_value': 0},
            'discount': {'required': False, 'min_value': 0},
        }

    def validate_purchased_on(self, value):
        if value > timezone.localdate():
            raise serializers.ValidationError('Tanggal tidak boleh di masa depan.')
        return value

    def validate(self, data):
        ChangeType = InventoryTransaction.ChangeType
        request = self.context['request']
        item = data['item']

        # An item must belong to the caller's household (blocks cross-household writes)
        household = Household.objects.filter(members=request.user).first()
        if household is None or item.household_id != household.id:
            raise serializers.ValidationError({'item': 'Barang tidak ditemukan di rumah tanggamu.'})

        change = data['change_type']
        delta = data['quantity_delta']
        price = data.get('unit_price')

        # Signed-delta convention: stock in is positive, stock out is negative
        if delta == 0:
            raise serializers.ValidationError({'quantity_delta': 'Tidak boleh nol.'})
        if change in (ChangeType.PURCHASED, ChangeType.RESTOCKED) and delta <= 0:
            raise serializers.ValidationError(
                {'quantity_delta': 'Harus positif untuk pembelian dan restock.'})
        if change in (ChangeType.CONSUMED, ChangeType.WASTED) and delta >= 0:
            raise serializers.ValidationError(
                {'quantity_delta': 'Harus negatif untuk pemakaian dan barang dibuang.'})

        # Price only makes sense when stock comes in
        if price is not None and change not in (ChangeType.PURCHASED, ChangeType.RESTOCKED):
            raise serializers.ValidationError(
                {'unit_price': 'Hanya berlaku untuk pembelian dan restock.'})

        resulting_quantity = item.quantity + delta
        if resulting_quantity < 0:
            raise serializers.ValidationError({
                'quantity_delta': (
                    f"Stok tidak cukup. Jumlah saat ini {item.quantity}, "
                    f"hasilnya akan menjadi {resulting_quantity}"
                )
            })

        if data.get('discount') and change not in STOCK_IN:
            raise serializers.ValidationError(
                {'discount': 'Hanya berlaku untuk pembelian dan restock.'})

        return data

class TransactionHistorySerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source='item.name', read_only=True)
    item_unit = serializers.CharField(source='item.unit', read_only=True)
    username = serializers.CharField(source='user.username', read_only=True)
    store_name = serializers.CharField(source='receipt.store_name', read_only=True, default=None)

    class Meta:
        model = InventoryTransaction
        fields = [
            'id', 'item', 'item_name', 'item_unit', 'change_type',
            'quantity_delta', 'unit_price', 'discount', 'purchased_on',
            'receipt', 'store_name', 'source', 'note', 'created_at', 'username'
        ]

class ReceiptItemInputSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100)
    quantity = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal('0.01'))
    unit = serializers.CharField(max_length=20, required=False, default='pcs')
    unit_price = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=0, required=False, allow_null=True)
    discount = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=0, required=False, default=Decimal('0'))
    category = serializers.PrimaryKeyRelatedField(
        queryset=Category.objects.all(), required=False, allow_null=True)
    matched_item_id = serializers.IntegerField(required=False, allow_null=True)

    def validate(self, data):
        price = data.get('unit_price')
        if data['discount'] and (price is None or data['discount'] > price * data['quantity']):
            raise serializers.ValidationError(
                {'discount': f"Diskon untuk \"{data['name']}\" melebihi harga barang."})
        return data


class ReceiptCommitSerializer(serializers.Serializer):
    store_name = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    purchased_on = serializers.DateField()
    total = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    discount_total = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False, default=Decimal('0'))
    create_expense = serializers.BooleanField(required=False, default=False)
    items = ReceiptItemInputSerializer(many=True, allow_empty=False, max_length=100)

    def validate_purchased_on(self, value):
        if value > timezone.localdate():
            raise serializers.ValidationError('Tanggal struk tidak boleh di masa depan.')
        return value


class ReceiptLineSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source='item.name', read_only=True)
    item_unit = serializers.CharField(source='item.unit', read_only=True)

    class Meta:
        model = InventoryTransaction
        fields = ['id', 'item', 'item_name', 'item_unit', 'change_type',
                  'quantity_delta', 'unit_price', 'discount']


class ReceiptSerializer(serializers.ModelSerializer):
    uploaded_by_username = serializers.CharField(source='uploaded_by.username', read_only=True, default=None)
    item_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Receipt
        fields = ['id', 'store_name', 'purchased_on', 'total', 'discount_total',
                  'created_at', 'uploaded_by_username', 'item_count']


class ReceiptLineUpdateSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    quantity = serializers.DecimalField(
        max_digits=10, decimal_places=2, min_value=Decimal('0.01'), required=False)
    unit_price = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=0, required=False, allow_null=True)
    discount = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=0, required=False)


class ReceiptUpdateSerializer(serializers.Serializer):
    store_name = serializers.CharField(max_length=100, required=False, allow_blank=True)
    purchased_on = serializers.DateField(required=False)
    total = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    lines = ReceiptLineUpdateSerializer(many=True, required=False)

    def validate_purchased_on(self, value):
        if value > timezone.localdate():
            raise serializers.ValidationError('Tanggal struk tidak boleh di masa depan.')
        return value


class ReceiptDetailSerializer(ReceiptSerializer):
    lines = ReceiptLineSerializer(source='transactions', many=True, read_only=True)
    has_expense = serializers.SerializerMethodField()

    class Meta(ReceiptSerializer.Meta):
        fields = ReceiptSerializer.Meta.fields + ['lines', 'has_expense']

    def get_has_expense(self, obj):
        return obj.expenses.exists()