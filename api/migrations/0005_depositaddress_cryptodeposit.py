# Hand-written migration for the self-custody crypto-deposit models
# (DepositAddress + CryptoDeposit). Kept hand-written because makemigrations is
# not run in the review sandbox; field definitions mirror api/models.py exactly.
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0004_gameround'),
    ]

    operations = [
        migrations.CreateModel(
            name='DepositAddress',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('address', models.CharField(db_index=True, max_length=64, unique=True)),
                ('derivation_index', models.PositiveIntegerField(unique=True)),
                ('asset', models.CharField(default='USDT-TRC20', max_length=20)),
                ('is_active', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('user', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='deposit_address', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ('derivation_index',),
            },
        ),
        migrations.CreateModel(
            name='CryptoDeposit',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('tx_hash', models.CharField(db_index=True, max_length=80)),
                ('to_address', models.CharField(max_length=64)),
                ('from_address', models.CharField(blank=True, max_length=64)),
                ('amount_base_units', models.BigIntegerField(default=0)),
                ('amount_usd', models.DecimalField(decimal_places=2, default=0, max_digits=12)),
                ('status', models.CharField(choices=[('pending', 'Pending'), ('confirmed', 'Confirmed'), ('credited', 'Credited'), ('failed', 'Failed')], db_index=True, default='pending', max_length=12)),
                ('block_number', models.BigIntegerField(blank=True, null=True)),
                ('confirmations', models.IntegerField(default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('credited_at', models.DateTimeField(blank=True, null=True)),
                ('deposit_address', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='deposits', to='api.depositaddress')),
                ('transaction', models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='crypto_deposit', to='api.transaction')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='crypto_deposits', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ('-created_at',),
                'unique_together': {('tx_hash', 'to_address')},
            },
        ),
        migrations.AddIndex(
            model_name='cryptodeposit',
            index=models.Index(fields=['user', 'status'], name='api_crypto_user_status_idx'),
        ),
    ]
