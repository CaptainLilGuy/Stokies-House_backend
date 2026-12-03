from rest_framework import generics, permissions
from rest_framework.exceptions import ValidationError
from .models import Expense
from .serializers import ExpenseSerializer
from households.models import Household

def get_user_household(user):
    return Household.objects.filter(members=user).first()

LINKED_MSG = 'Pengeluaran dari struk diubah atau dihapus lewat halaman struk.'

class ExpenseListCreateView(generics.ListCreateAPIView):
    serializer_class = ExpenseSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        household = get_user_household(self.request.user)
        return Expense.objects.filter(household=household).select_related('receipt').order_by('-date')

    def perform_create(self, serializer):
        household = get_user_household(self.request.user)
        serializer.save(household=household, logged_by=self.request.user)

class ExpenseDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = ExpenseSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        household = get_user_household(self.request.user)
        return Expense.objects.filter(household=household).select_related('receipt')

    def perform_update(self, serializer):
        if serializer.instance.receipt_id:
            raise ValidationError({'receipt': LINKED_MSG})
        serializer.save()

    def perform_destroy(self, instance):
        if instance.receipt_id:
            raise ValidationError({'receipt': LINKED_MSG})
        instance.delete()