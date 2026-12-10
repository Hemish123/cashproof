from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('analyzer', '0009_chat_reply_pending'),
    ]

    operations = [
        migrations.AddField(
            model_name='transaction',
            name='reviewer_confirmed_interbank',
            field=models.BooleanField(blank=True, default=False, null=True),
        ),
    ]
