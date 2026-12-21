"""Offline regressions for meaningful source choice and honest missing evidence."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.creator_studio.evidence import evidence_projection
from app.creator_studio.personalization import performance_context, relevance, selection_key
from app.dev.personalization_fixtures import CASES, NOTE, author


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("language", ["ru", "en"])
def test_relevant_normalized_examples_over_raw_views(case: str, language: str) -> None:
    sources, observations = author(case)
    performance = performance_context(
        {
            UUID(source["content_id"]): datetime.fromisoformat(
                source["profile"]["source"]["published_at"]
            )
            for source in sources
        },
        observations,
    )
    for source in sources:
        source["comparable_performance"] = performance.get(source["content_id"])
    selected = sorted(
        sources, key=lambda source: selection_key(source, NOTE[language], set()), reverse=True
    )[:5]
    if case == "new":
        assert not selected and not performance
        return
    first = selected[0]
    assert UUID(first["content_id"]).int < (1012 if case == "many" else 1002)
    metrics = {fact["metric"]: fact for fact in first["comparable_performance"]["metrics"]}
    assert metrics["save_rate"]["value"] == "0.1"
    assert metrics["save_rate"]["above_median"] is True
    assert metrics["views"]["above_median"] is False
    assert metrics["save_rate"]["cohort_size"] == len(sources)
    if case == "mixed":
        assert metrics["share_rate"]["cohort_size"] == 3
        assert metrics["share_rate"]["median"] is None
    wire = evidence_projection({"sources": selected})
    assert "snapshot_ids" not in str(wire)
    assert all(relevance(NOTE[language], source) for source in selected)


def test_shared_observation_required_and_history_never_reconstructed() -> None:
    sources, observations = author("mixed")
    published = {
        UUID(source["content_id"]): datetime.fromisoformat(
            source["profile"]["source"]["published_at"]
        )
        for source in sources
    }
    mismatched = [
        replace(row, observed_at=row.observed_at + timedelta(hours=1))
        if row.metric_name == "reach"
        else row
        for row in observations
    ]
    results = performance_context(published, mismatched)
    assert all(fact["metric"] == "views" for item in results.values() for fact in item["metrics"])
    lifetime = [
        replace(row, observed_at=row.observed_at + timedelta(days=30)) for row in observations
    ]
    assert performance_context(published, lifetime) == {}


def test_irrelevant_json_keys_and_hypotheses_do_not_match_note() -> None:
    source = deepcopy(author("mixed")[0][0])
    source["profile"]["source"]["caption"] = "A mountain landscape / Горный пейзаж"
    source["profile"]["ai_hypotheses"] = {"theme": NOTE["en"]}
    source["profile"]["statistical_facts"] = [{"name": "desk", "value": "1000000"}]
    assert relevance(NOTE["en"], source) == 0
    assert relevance(NOTE["ru"], source) == 0
    assert selection_key(source, NOTE["en"], set())[2] == Decimal(-1)


def test_sparse_population_zero_denominator_and_measured_zero() -> None:
    sources, observations = author("mixed")
    publications = {
        UUID(source["content_id"]): datetime.fromisoformat(
            source["profile"]["source"]["published_at"]
        )
        for source in sources[:4]
    }
    measured = [
        replace(row, metric_value=Decimal(0)) if row.metric_name == "saves" else row
        for row in observations
    ]
    results = performance_context(publications, measured)
    assert len(results) == 4  # Foreign content cannot expand the comparison population.
    facts = results[str(next(iter(publications)))]["metrics"]
    save = next(fact for fact in facts if fact["metric"] == "save_rate")
    assert save["value"] == "0" and save["median"] is None
    assert save["cohort_size"] == 4
    zero_reach = [
        replace(row, metric_value=Decimal(0)) if row.metric_name == "reach" else row
        for row in observations
    ]
    results = performance_context(publications, zero_reach)
    assert all(fact["metric"] == "views" for entry in results.values() for fact in entry["metrics"])


def test_normalized_outcome_breaks_equal_relevance_tie() -> None:
    sources, observations = author("mixed")
    performance = performance_context(
        {
            UUID(source["content_id"]): datetime.fromisoformat(
                source["profile"]["source"]["published_at"]
            )
            for source in sources
        },
        observations,
    )
    strong, popular = sources[0], sources[-1]
    popular["profile"]["source"]["caption"] = strong["profile"]["source"]["caption"]
    for source in (strong, popular):
        source["comparable_performance"] = performance[source["content_id"]]
    for language in ("ru", "en"):
        assert relevance(NOTE[language], strong) == relevance(NOTE[language], popular)
        assert selection_key(strong, NOTE[language], set()) > selection_key(
            popular, NOTE[language], set()
        )


def test_short_russian_noun_inflection_still_finds_owned_text() -> None:
    source = deepcopy(author("mixed")[0][0])
    source["profile"]["source"]["caption"] = "Уборка стола"
    assert relevance("Освобождаю стол", source) == 1
