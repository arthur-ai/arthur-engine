import uuid

from sqlalchemy.dialects.postgresql import Insert as PGInsertType
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import Insert as SQLiteInsertType
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from db_models import DatabaseContinuousEvalTraceVerdict


class ContinuousEvalTraceVerdictsRepository:
    def __init__(self, db_session: Session):
        self.db_session = db_session

    def get_verdicts(
        self,
        task_id: str,
        continuous_eval_ids: list[uuid.UUID],
        trace_ids: list[str],
    ) -> list[DatabaseContinuousEvalTraceVerdict]:
        return (
            self.db_session.query(DatabaseContinuousEvalTraceVerdict)
            .filter(
                DatabaseContinuousEvalTraceVerdict.task_id == task_id,
                DatabaseContinuousEvalTraceVerdict.continuous_eval_id.in_(
                    continuous_eval_ids,
                ),
                DatabaseContinuousEvalTraceVerdict.trace_id.in_(trace_ids),
            )
            .all()
        )

    def save_verdict(
        self,
        verdict: DatabaseContinuousEvalTraceVerdict,
    ) -> DatabaseContinuousEvalTraceVerdict:
        """Stores the verdict unless one is already stored for its eval, eval version
        and trace, and returns the stored one: when two callers judge the same trace
        at once, both return the first verdict."""
        is_postgres = bool(
            self.db_session.bind and self.db_session.bind.dialect.name == "postgresql",
        )
        values = {
            column.name: getattr(verdict, column.name)
            for column in DatabaseContinuousEvalTraceVerdict.__table__.columns
        }
        stmt: PGInsertType | SQLiteInsertType
        if is_postgres:
            stmt = pg_insert(DatabaseContinuousEvalTraceVerdict).values(values)
        else:
            stmt = sqlite_insert(DatabaseContinuousEvalTraceVerdict).values(values)
        self.db_session.execute(stmt.on_conflict_do_nothing())
        self.db_session.commit()
        return (
            self.db_session.query(DatabaseContinuousEvalTraceVerdict)
            .filter(
                DatabaseContinuousEvalTraceVerdict.continuous_eval_id
                == verdict.continuous_eval_id,
                DatabaseContinuousEvalTraceVerdict.eval_name == verdict.eval_name,
                DatabaseContinuousEvalTraceVerdict.eval_version == verdict.eval_version,
                DatabaseContinuousEvalTraceVerdict.trace_id == verdict.trace_id,
            )
            .one()
        )
