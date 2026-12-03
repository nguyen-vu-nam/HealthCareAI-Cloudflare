from datetime import datetime, time, timedelta

from django.utils import timezone
from django.db.models import Sum

from .models import (
    Reminder,
    DailyGoal,
    WaterLog,
    SleepLog,
    ActivityLog,
)
from .push import send_to_user


def _time_hhmm(value):
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%H:%M")
    return str(value)[:5]


def process_due_jobs():
    now = timezone.localtime(timezone.now())
    today = now.date()
    current_time = now.strftime("%H:%M")

    sent_reminders = 0
    failed_reminders = 0

    # Xử lý nhắc nhở: gửi khi đã đến hoặc quá giờ,
    # nhưng mỗi nhắc nhở chỉ gửi tối đa một lần trong ngày.
    reminders = Reminder.objects.filter(
        enabled=True
    ).select_related("user")

    for reminder in reminders:
        reminder_time = _time_hhmm(reminder.reminder_time)

        if not reminder_time or reminder_time > current_time:
            continue

        if reminder.last_sent_on == today:
            continue

        try:
            result = send_to_user(
                reminder.user,
                "HealthCare AI · Nhắc nhở",
                reminder.title,
            )

            if result.get("sent", 0) > 0:
                reminder.last_sent_on = today

                if not reminder.repeat_daily:
                    reminder.enabled = False

                reminder.save(
                    update_fields=["last_sent_on", "enabled"]
                )
                sent_reminders += 1
            else:
                failed_reminders += 1
                print(
                    f"Reminder #{reminder.pk} not sent: "
                    f"{result.get('message', 'Unknown error')}"
                )

        except Exception as exc:
            failed_reminders += 1
            print(f"Reminder #{reminder.pk} failed: {exc}")

    # Tính khoảng thời gian đầu ngày và đầu ngày kế tiếp
    # theo múi giờ Django, tránh SQLite/D1 datetime_cast_date.
    current_tz = timezone.get_current_timezone()

    start_of_day = timezone.make_aware(
        datetime.combine(today, time.min),
        current_tz,
    )
    start_of_next_day = timezone.make_aware(
        datetime.combine(today + timedelta(days=1), time.min),
        current_tz,
    )

    # Xử lý nhắc nhở mục tiêu sức khỏe.
    goals = DailyGoal.objects.all().select_related("user")

    for goal in goals:
        alert_time = _time_hhmm(goal.alert_time)

        if not alert_time or alert_time > current_time:
            continue

        if goal.last_alert_on == today:
            continue

        try:
            water_done = (
                WaterLog.objects.filter(
                    user=goal.user,
                    recorded_at__gte=start_of_day,
                    recorded_at__lt=start_of_next_day,
                ).aggregate(v=Sum("amount_ml"))["v"] or 0
            )

            sleep_done = (
                SleepLog.objects.filter(
                    user=goal.user,
                    sleep_date=today,
                ).aggregate(v=Sum("sleep_hours"))["v"] or 0
            )

            activity_done = (
                ActivityLog.objects.filter(
                    user=goal.user,
                    activity_date=today,
                ).aggregate(v=Sum("duration_minutes"))["v"] or 0
            )

            missing = []

            if water_done < goal.water_ml:
                missing.append(
                    f"nước {water_done}/{goal.water_ml} ml"
                )

            if sleep_done < goal.sleep_hours:
                missing.append(
                    f"ngủ {sleep_done:g}/{goal.sleep_hours:g} giờ"
                )

            if activity_done < goal.activity_minutes:
                missing.append(
                    f"vận động {activity_done}/{goal.activity_minutes} phút"
                )

            if not missing:
                continue

            result = send_to_user(
                goal.user,
                "HealthCare AI · Tổng kết hôm nay",
                "Bạn còn thiếu mục tiêu: "
                + ", ".join(missing)
                + ". Hãy xem lại kế hoạch sức khỏe nhé!",
            )

            if result.get("sent", 0) > 0:
                goal.last_alert_on = today
                goal.save(update_fields=["last_alert_on", "updated_at"])
            else:
                print(
                    f"DailyGoal user #{goal.user_id} not sent: "
                    f"{result.get('message', 'Unknown error')}"
                )

        except Exception as exc:
            print(f"DailyGoal user #{goal.user_id} failed: {exc}")

    print(
        f"Cron completed at {now.isoformat()}; "
        f"reminders sent={sent_reminders}; "
        f"reminders failed={failed_reminders}"
    )
