import os

from alembic import context
from sqlalchemy import create_engine, pool
from sqlalchemy.engine import Connection

from second_brain.analysis.budget import AnalysisBudget  # noqa: F401
from second_brain.analysis.ocr_models import OCRSnapshot  # noqa: F401
from second_brain.brief_models import EventLink  # noqa: F401
from second_brain.capture_models import Base
from second_brain.comparison_models import PilotComparison  # noqa: F401
from second_brain.decision_models import Decision
from second_brain.revocation_models import RevocationReceipt  # noqa: F401
from second_brain.rss_models import RssSubscription  # noqa: F401
from second_brain.settings import local_database_url
from second_brain.telegram.batch_analysis_models import BatchAnalysisAttempt  # noqa: F401
from second_brain.telegram.batch_models import BatchVersion  # noqa: F401
from second_brain.telegram.bot_models import PersonalBotLink  # noqa: F401
from second_brain.telegram.models import TelegramBinding  # noqa: F401


def migrate(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Decision.metadata)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(dialect_name="postgresql", target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
else:
    supplied = context.config.attributes.get("connection")
    if supplied is not None:
        migrate(supplied)
    else:
        engine = create_engine(
            local_database_url(
                os.environ.get("SECOND_BRAIN_MIGRATION_DATABASE_URL")
                or os.environ["SECOND_BRAIN_DATABASE_URL"]
            ),
            poolclass=pool.NullPool,
            hide_parameters=True,
        )
        try:
            with engine.connect() as connection:
                migrate(connection)
        finally:
            engine.dispose()
