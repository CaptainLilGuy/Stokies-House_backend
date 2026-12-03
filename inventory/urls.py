from django.urls import path
from .price_tracking import (ReceiptCommitView, ReceiptListView, ReceiptDetailView, ItemPriceHistoryView)
from .views import CategoryListCreateView, CategoryDetailView, TagListCreateView, TagDetailView, ItemListCreateView, ItemDetailView, InventoryTransactionListCreateView, ProcessAutoDecrementsView, ParseReceiptView, TransactionHistoryView, AdjustItemQuantityView

urlpatterns = [
    path('categories/', CategoryListCreateView.as_view()),
    path('categories/<int:pk>/', CategoryDetailView.as_view()),
    path('tags/', TagListCreateView.as_view()),
    path('tags/<int:pk>/', TagDetailView.as_view()),
    path('items/', ItemListCreateView.as_view()),
    path('items/<int:pk>/', ItemDetailView.as_view()),
    path('transactions/', InventoryTransactionListCreateView.as_view()),
    path('process-auto-decrements/', ProcessAutoDecrementsView.as_view()),
    path('ocr-parse/', ParseReceiptView.as_view()),
    path('transactions/history/', TransactionHistoryView.as_view()),
    path('receipts/', ReceiptListView.as_view()),
    path('receipts/commit/', ReceiptCommitView.as_view()),
    path('receipts/<int:pk>/', ReceiptDetailView.as_view()),
    path('items/<int:pk>/price-history/', ItemPriceHistoryView.as_view()),
    path('items/<int:pk>/adjust/', AdjustItemQuantityView.as_view()),
]