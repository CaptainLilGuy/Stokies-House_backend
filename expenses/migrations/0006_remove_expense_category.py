from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('expenses', '0005_expense_receipt'),
    ]

    operations = [
        migrations.RemoveField(model_name='expense', name='category'),
    ]