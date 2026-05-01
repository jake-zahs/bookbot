import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# DATABASE_URL must be set in the environment before running alembic.
# alembic.ini intentionally leaves sqlalchemy.url blank so that configparser
# never tries to interpolate it (% chars in AAD usernames like jhebert%40...
# would otherwise cause InterpolationMissingOptionError).
database_url = os.getenv("DATABASE_URL", "")
if not database_url:
    raise RuntimeError(
        "DATABASE_URL environment variable is not set.\n"
        "For prod (password): "
        "export DATABASE_URL='postgresql+psycopg2://USER:PASS@HOST/bookbot?sslmode=require'\n"
        "For prod (AAD token): "
        "export DATABASE_URL='postgresql+psycopg2://USER@HOST/bookbot?sslmode=require'\n"
    )

# Replace % with %% so configparser emits a single % back when reading the URL,
# preserving URL-encoded chars (e.g. %40 for @ in an AAD username).
config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(url=url, target_metadata=None, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # Use create_engine directly from the resolved URL rather than
    # engine_from_config, which re-reads the raw configparser section and
    # re-triggers interpolation on the (now-blank) sqlalchemy.url key.
    url = config.get_main_option("sqlalchemy.url")
    connectable = create_engine(url, poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=None)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
