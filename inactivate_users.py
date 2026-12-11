"""
brAIght -- daily job, run once a day by the Render Cron Job (Command: python inactivate_users.py).

It does two things, each by calling a function that lives in the database
(both created by inactivate_stale_users.sql, so the rules themselves are in the database):

  1. inactivate_stale_users()      marks users 'inactive' after 60 days without a login.
  2. prepare_daily_task_popups()   for every active user who has one or more open "My Tasks"
                                   tasks for today, prepares the popup that the website shows
                                   once, the next time that user logs in.

The two steps are independent: if one fails, the other still runs, the error is printed to the
Render log and the job ends with a failure status so you notice it.

Uses the same database settings as the web service (DATABASE_URL, or
DB_HOST / DB_NAME / DB_USER / DB_PASSWORD ...), so copy those environment
variables to the cron job. Keep this file next to app.py.

Schedule: Render cron times are UTC. India is UTC+5:30, so for example "30 22 * * *" runs at
04:00 India time, before users start their day. It is safe to run the job more than once a day.
"""

import sys

from app import get_connection

INACTIVE_AFTER_DAYS = 60


def inactivate_stale_users():
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT inactivate_stale_users(%s)", (INACTIVE_AFTER_DAYS,))
        count = cur.fetchone()[0]
    print(f"Inactivated {count} user(s) with no login for {INACTIVE_AFTER_DAYS}+ days.")


def prepare_task_popups():
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT prepare_daily_task_popups()")
        count = cur.fetchone()[0]
    print(f"Prepared the daily task popup for {count} user(s).")


def main():
    failed = False
    # Inactivate first, so a user who was just inactivated does not get a popup.
    for step in (inactivate_stale_users, prepare_task_popups):
        try:
            step()
        except Exception as exc:                       # keep going: the other step may still work
            failed = True
            print(f"ERROR in {step.__name__}: {exc}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
