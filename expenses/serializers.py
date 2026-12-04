from rest_framework import serializers
from .models import Expense
from households.models import Household

class ExpenseSerializer(serializers.ModelSerializer):
    logged_by_username = serializers.CharField(source='logged_by.username', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True, default=None)
    receipt_store = serializers.CharField(source='receipt.store_name', read_only=True, default=None)

    class Meta:
        model = Expense
        fields = [
            'id', 'household', 'logged_by', 'logged_by_username',
            'item', 'item_name', 'receipt', 'receipt_store',
            'description', 'amount', 'date', 'source', 'created_at'
        ]
        read_only_fields = ['household', 'logged_by', 'receipt', 'created_at']
        extra_kwargs = {
            'item': {'required': False, 'allow_null': True},
        }

    def validate_item(self, item):
        if item is None:
            return item
        household = Household.objects.filter(
            members=self.context['request'].user).first()
        if household is None or item.household_id != household.id:
            raise serializers.ValidationError('Barang tidak ditemukan di rumah tanggamu.')
        return item