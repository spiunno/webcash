from django.apps import AppConfig


def _configure_sqlite_wal(sender, connection, **kwargs):
    """Enable WAL journal mode on file-backed SQLite to avoid background-import lock errors."""
    if connection.vendor != 'sqlite':
        return
    db_name = str(connection.settings_dict.get('NAME', ''))
    if not db_name or db_name == ':memory:' or 'mode=memory' in db_name:
        return
    with connection.cursor() as cursor:
        cursor.execute('PRAGMA journal_mode=WAL;')
        cursor.execute('PRAGMA busy_timeout=20000;')


class LedgerConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'ledger'

    def ready(self):
        from django.db.backends.signals import connection_created
        connection_created.connect(_configure_sqlite_wal, dispatch_uid='ledger_sqlite_wal')
