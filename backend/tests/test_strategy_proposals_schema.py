from typing import cast

from sqlalchemy import Table

from app.planning.models import CreatorStrategyProposal


def test_creator_strategy_proposal_schema_has_owned_lineage_and_ordering_index() -> None:
    table = cast(Table, CreatorStrategyProposal.__table__)

    assert table.name == "creator_strategy_proposals"
    assert {foreign_key.target_fullname for foreign_key in table.foreign_keys} == {
        "creators.id",
        "creator_profile_baselines.id",
        "content_brief_outcome_learnings.id",
    }
    assert table.c.source_outcome_learning_id.nullable
    assert table.c.evidence.nullable
    assert not table.c.source_creator_profile_baseline_id.nullable
    assert {(index.name, tuple(index.columns.keys())) for index in table.indexes} == {
        ("creator_strategy_proposal_creator_created", ("creator_id", "created_at", "id"))
    }
