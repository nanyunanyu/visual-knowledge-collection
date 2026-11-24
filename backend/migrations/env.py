from alembic import context
from sqlalchemy import create_engine, pool

from app.infrastructure.database import database_url


def run():
    connection = context.config.attributes.get('connection')
    if connection is not None:
        migrate(connection)
    else:
        engine = create_engine(database_url(), poolclass=pool.NullPool)
        with engine.connect() as connection:
            migrate(connection)


def migrate(connection):
    context.configure(connection=connection, transactional_ddl=True)
    with context.begin_transaction():
        context.run_migrations()


run()
