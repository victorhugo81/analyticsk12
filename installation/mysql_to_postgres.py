"""
Copy all data from an existing MySQL install into the new Postgres database.

Before running it:
  1. The MySQL database must be on its last migration (b8d4e2f6a1c3).
  2. The Postgres database must be migrated and empty (don't run the seeders first).
  3. .env must keep the old SECRET_KEY, BLIND_INDEX_KEY and DATA_ENCRYPTION_KEY, or the
     copied emails, SSIDs and passwords can't be read.
  4. Stop the app, so nothing writes to either database during the copy.

Usage (from the project root; reads MYSQL_DATABASE_URL and DATABASE_URL from .env):
    uv run --group mysql-import python installation/mysql_to_postgres.py

MySQL is only read. The Postgres side is one transaction: if anything fails or a row count
doesn't match, nothing is saved.
"""
import os
import sys
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from sqlalchemy import create_engine, func, inspect, select, text

LAST_MYSQL_REVISION = 'b8d4e2f6a1c3'
# Tables added after the move to Postgres; MySQL never had them.
POSTGRES_ONLY_TABLES = {'school_calendar'}
BATCH = 5000


def main():
    from main import create_app, db
    import application.models  # noqa: F401  (registers the tables)
    from application.utils import reset_id_sequences

    source_url = os.environ.get('MYSQL_DATABASE_URL', '')
    if not source_url.startswith('mysql'):
        sys.exit('Set MYSQL_DATABASE_URL (mysql+pymysql://user:password@host/database) in .env.')

    app = create_app('development')
    with app.app_context():
        if db.engine.dialect.name != 'postgresql':
            sys.exit('DATABASE_URL must point to the Postgres database.')
        tables = db.metadata.sorted_tables
        source = create_engine(source_url)

        with source.connect() as src:
            src = src.execution_options(isolation_level='REPEATABLE READ')
            revision = src.execute(text('SELECT version_num FROM alembic_version')).scalar()
            if revision != LAST_MYSQL_REVISION:
                sys.exit(f'MySQL is at migration {revision}, expected {LAST_MYSQL_REVISION}. '
                         'Upgrade it with the last MySQL release of the app first.')

            missing = [t.name for t in tables if not inspect(db.engine).has_table(t.name)]
            if missing:
                sys.exit('Postgres is not migrated yet. Run: flask --app main.py db upgrade')
            not_empty = [t.name for t in tables
                         if db.session.execute(select(func.count()).select_from(t)).scalar()]
            if not_empty:
                sys.exit(f"Postgres already has data in: {', '.join(not_empty)}. "
                         'Import into an empty database.')

            for table in (t for t in tables if t.name not in POSTGRES_ONLY_TABLES):
                copied = 0
                rows = src.execution_options(stream_results=True).execute(select(table)).mappings()
                for batch in rows.partitions(BATCH):
                    db.session.execute(table.insert(), [dict(r) for r in batch])
                    copied += len(batch)
                expected = src.execute(select(func.count()).select_from(table)).scalar()
                saved = db.session.execute(select(func.count()).select_from(table)).scalar()
                if not expected == copied == saved:
                    db.session.rollback()
                    sys.exit(f'{table.name}: {expected} rows in MySQL, {saved} in Postgres. Nothing was saved.')
                print(f'  {table.name:28}{saved:>10,}')

        reset_id_sequences(db.session, db.metadata)
        db.session.commit()
        print('Import complete.')


if __name__ == '__main__':
    main()
