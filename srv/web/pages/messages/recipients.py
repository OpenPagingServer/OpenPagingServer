from group_features import fetch_group_rows
from srv.web.app import db, filter_group_rows_for_user, filter_group_rows_for_user_interface


def recipient_groups(user):
    conn = db()
    try:
        with conn.cursor() as cursor:
            groups = fetch_group_rows(cursor)
    finally:
        conn.close()
    return filter_group_rows_for_user_interface(user, filter_group_rows_for_user(user, groups))
