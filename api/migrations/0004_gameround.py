# Hand-written migration for the server-authoritative GameRound model.
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0003_rename_amount_ngn_transaction_amount_usd_and_more'),
    ]

    operations = [
        migrations.CreateModel(
            name='GameRound',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('game_type', models.CharField(choices=[('dice', 'Dice'), ('mines', 'Mines'), ('wheel', 'Fortune Wheel'), ('aviator', 'Aviator')], max_length=10)),
                ('status', models.CharField(choices=[('active', 'Active'), ('won', 'Won'), ('lost', 'Lost'), ('cashed_out', 'Cashed Out')], default='active', max_length=12)),
                ('bet_amount', models.DecimalField(decimal_places=2, max_digits=12)),
                ('multiplier', models.DecimalField(decimal_places=2, default=0, max_digits=12)),
                ('payout', models.DecimalField(decimal_places=2, default=0, max_digits=12)),
                ('server_seed', models.CharField(max_length=64)),
                ('hashed_server_seed', models.CharField(max_length=64)),
                ('client_seed', models.CharField(max_length=64)),
                ('nonce', models.IntegerField(default=0)),
                ('server_state', models.JSONField(blank=True, default=dict)),
                ('public_state', models.JSONField(blank=True, default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('settled_at', models.DateTimeField(blank=True, null=True)),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='game_rounds', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ('-created_at',),
            },
        ),
        migrations.AddIndex(
            model_name='gameround',
            index=models.Index(fields=['user', 'game_type', 'status'], name='api_gamerou_user_id_idx'),
        ),
        migrations.AlterField(
            model_name='transaction',
            name='transaction_type',
            field=models.CharField(choices=[('deposit', 'Deposit'), ('withdrawal', 'Withdrawal'), ('ticket_purchase', 'Ticket Purchase'), ('win_payout', 'Win Payout'), ('game_bet', 'Game Bet')], max_length=20),
        ),
        migrations.AddField(
            model_name='lotterydraw',
            name='hashed_server_seed',
            field=models.CharField(blank=True, help_text='Public SHA-256 commitment, published before the draw closes', max_length=64, null=True),
        ),
    ]
