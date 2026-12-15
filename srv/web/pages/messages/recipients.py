from group_features import fetch_group_rows
from srv.web.app import accessible_group_ids_for_user, db, filter_group_rows_for_user_interface


def recipient_groups(user):
    allowed = accessible_group_ids_for_user(user)
    if allowed is not None and not allowed:
        return []
    conn = db()
    try:
        with conn.cursor() as cursor:
            groups = fetch_group_rows(cursor, allowed)
    finally:
        conn.close()
    return filter_group_rows_for_user_interface(user, groups)
