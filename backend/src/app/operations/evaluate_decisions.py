"""A single explicit, bounded evaluation pass; invoke every five minutes externally."""

import argparse
import asyncio
import logging
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.metric_horizons import METRIC_HORIZON_AGES, MetricHorizon
from app.infrastructure.database import SessionLocal, close_database
from app.infrastructure.persistence.decision_outcomes import DecisionOutcomeService

logger = logging.getLogger(__name__)


class EvaluateCreatorExperiments:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = sessions
        self._outcomes = DecisionOutcomeService(sessions)

    async def run(
        self,
        creator_id: UUID,
        account_id: UUID,
        evaluation_at: datetime | None = None,
    ) -> int:
        async with self._sessions() as session:
            cutoff = evaluation_at or await session.scalar(text("SELECT clock_timestamp()"))
            assert cutoff is not None
            decisions = (
                (
                    await session.execute(
                        text("""
                SELECT e.decision_id FROM decision_executions e
                JOIN social_accounts a ON a.id = e.social_account_id
                LEFT JOIN LATERAL (
                    SELECT MAX(v.evaluation_at) AS cutoff FROM decision_outcome_evaluations v
                    WHERE v.execution_id = e.id AND v.available_at <= :cutoff
                ) latest ON true
                WHERE e.creator_id = :creator AND e.social_account_id = :account
                  AND a.creator_id = :creator AND e.available_at <= :cutoff
                  AND (latest.cutoff IS NULL OR EXISTS (
                    SELECT 1 FROM decision_trial_publications p
                    JOIN decision_execution_trials t ON t.id = p.trial_id
                    JOIN metric_snapshots s ON s.content_item_id = p.content_item_id
                    WHERE t.execution_id = e.id AND s.metric_name = e.metric
                      AND s.metric_available_at IS NOT NULL AND s.observed_at <= :cutoff
                      AND GREATEST(s.metric_available_at, s.fetched_at) > latest.cutoff
                      AND GREATEST(s.metric_available_at, s.fetched_at) <= :cutoff
                  ) OR EXISTS (
                    SELECT 1 FROM decision_execution_deviations d
                    WHERE d.execution_id = e.id AND d.available_at > latest.cutoff
                      AND d.available_at <= :cutoff
                  ) OR EXISTS (
                    SELECT 1 FROM decision_execution_trials t
                    JOIN decision_trial_publications p ON p.trial_id = t.id
                    JOIN content_items c ON c.id = p.content_item_id
                    WHERE t.execution_id = e.id AND (
                      (p.available_at > latest.cutoff AND p.available_at <= :cutoff)
                      OR (c.updated_at > latest.cutoff AND c.updated_at <= :cutoff)
                      OR (c.published_at + CASE e.horizon
                            WHEN '24h' THEN CAST(:age24 AS interval)
                            WHEN '72h' THEN CAST(:age72 AS interval)
                            WHEN '7d' THEN CAST(:age7 AS interval) END > latest.cutoff
                          AND c.published_at + CASE e.horizon
                            WHEN '24h' THEN CAST(:age24 AS interval)
                            WHEN '72h' THEN CAST(:age72 AS interval)
                            WHEN '7d' THEN CAST(:age7 AS interval) END <= :cutoff)
                    )
                  ))
                ORDER BY e.available_at, e.decision_id LIMIT 101
            """),
                        dict(
                            creator=creator_id,
                            account=account_id,
                            cutoff=cutoff,
                            age24=METRIC_HORIZON_AGES[MetricHorizon.HOURS_24],
                            age72=METRIC_HORIZON_AGES[MetricHorizon.HOURS_72],
                            age7=METRIC_HORIZON_AGES[MetricHorizon.DAYS_7],
                        ),
                    )
                )
                .scalars()
                .all()
            )
        if len(decisions) > 100:
            raise RuntimeError("Evaluation pass exceeds the controlled MVP limit of 100 executions")
        failures = 0
        for decision_id in decisions:
            try:
                result = await self._outcomes.evaluate(decision_id, cutoff)
                logger.info(
                    "decision_outcome_evaluation decision_id=%s status=%s evaluation_id=%s",
                    str(decision_id),
                    result.lifecycle_status.value,
                    result.evaluation_id,
                    extra={
                        "decision_id": str(decision_id),
                        "status": result.lifecycle_status.value,
                        "evaluation_id": str(result.evaluation_id)
                        if result.evaluation_id
                        else None,
                    },
                )
            except Exception as error:
                failures += 1
                logger.error(
                    "decision_outcome_evaluation_failed decision_id=%s error_type=%s",
                    str(decision_id),
                    type(error).__name__,
                    extra={
                        "decision_id": str(decision_id),
                        "error_type": type(error).__name__,
                    },
                )
        if failures:
            raise RuntimeError(f"{failures} evaluation commands failed; inspect structured logs")
        return len(decisions)


async def _run(creator_id: UUID, account_id: UUID) -> None:
    try:
        attempted = await EvaluateCreatorExperiments().run(creator_id, account_id)
        logger.info("decision_outcome_pass attempted=%s", attempted)
    except Exception as error:
        logger.error("decision_outcome_pass_failed error_type=%s", type(error).__name__)
        raise SystemExit(1) from None
    finally:
        await close_database()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--creator-id", required=True, type=UUID)
    parser.add_argument("--account-id", required=True, type=UUID)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run(args.creator_id, args.account_id))


if __name__ == "__main__":
    main()
