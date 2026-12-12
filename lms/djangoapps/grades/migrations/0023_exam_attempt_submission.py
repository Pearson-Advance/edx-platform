from django.conf import settings
from django.db import migrations, models
from opaque_keys.edx.django.models import UsageKeyField


class Migration(migrations.Migration):

    dependencies = [
        ('grades', '0022_rename_persistentsubsectiongrade_first_attempted_course_id_user_id_first_course_id_user_id_idx_and_m'),
        ('submissions', '0001_initial'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ExamAttemptSubmission',
            fields=[
                ('attempt_id', models.PositiveBigIntegerField(primary_key=True, serialize=False)),
                ('subsection', UsageKeyField(max_length=255)),
                ('submission', models.OneToOneField(null=True, on_delete=models.SET_NULL, to='submissions.submission')),
                ('user', models.ForeignKey(on_delete=models.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
        ),
    ]
