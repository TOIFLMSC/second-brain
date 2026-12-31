"""Grant the API role its initial table permissions after migrating the local database."""

import os

from sqlalchemy import create_engine

from second_brain.db import grant_runtime_privileges
from second_brain.settings import local_database_url


def main() -> None:
    url = local_database_url(os.environ["SECOND_BRAIN_MIGRATION_DATABASE_URL"])
    engine = create_engine(url, hide_parameters=True)
    try:
        with engine.begin() as connection:
            grant_runtime_privileges(connection, "sb_runtime")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
