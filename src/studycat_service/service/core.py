"""
Core orchestration that binds DB state <-> engine adapter.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Protocol

from adaptivetesting.models import ItemPool, TestItem
from prisma.models import Attempt, Item

from ..config import settings
from ..db import repo
from ..engine.adapter import (
    _make_test_item,
    build_multidim_model,
    choose_next_item,
    determine_all_mastered,
)
from ..models.multidimensional import MultidimensionalModel


@dataclass
class PublicItem:
    item_id: str
    skill: str
    stem: str
    options: list[str]
    figure_url: str | None = None
    reference: str | None = None


# A Protocol representing a Prisma Response or a SimpleNamespace
# returned by step_attempt's fallback path (no response_id, only item_id and answer_index).
class _ResponseLike(Protocol):
    """
    The fields of a Response that theta estimation reads. Met by a Response
    record with its item included, and by a response not yet saved to the DB.
    """
    itemId: str
    isCorrect: bool
    item: Item | None


def _label_from_index(idx: int) -> str:
    # TODO: Don't restrict to A..D.
    mapping = ["A", "B", "C", "D"]
    return mapping[idx]


def _index_from_label(label: str) -> int:
    # TODO: Don't restrict to A..D.
    return {"A": 0, "B": 1, "C": 2, "D": 3}[label]


def _build_item_pools(
        items: Iterable[Item]
    ) -> tuple[list[str], dict[str, ItemPool], dict[TestItem, str], dict[TestItem, str]]:
    """
    Create ItemPools per concept and maintain reverse maps:
    - testitem_to_itemid: map TestItem -> DB Item.id
    - testitem_to_skill:  map TestItem -> concept/module
    """
    by_concept: dict[str, list[TestItem]] = {}
    testitem_to_itemid: dict[TestItem, str] = {}
    testitem_to_skill: dict[TestItem, str] = {}

    for it in items:
        module_id = it.moduleId
        # Skip inactive or untagged items
        if not it.active or not module_id:
            continue
        # Guard: ensure we have IRT params (ASSUMPTION: non-null a/b/c)
        if it.irtA is None or it.irtB is None or it.irtC is None:
            continue

        ti = _make_test_item(a=float(it.irtA), b=float(it.irtB), c=float(it.irtC))
        by_concept.setdefault(module_id, []).append(ti)
        testitem_to_itemid[ti] = it.id
        testitem_to_skill[ti] = module_id

    concepts = sorted(by_concept.keys())
    pools = {c: ItemPool(lst) for c, lst in by_concept.items()}
    return concepts, pools, testitem_to_itemid, testitem_to_skill


def _public_item_payload(db_item: Item) -> PublicItem:
    """
    Convert a Prisma Item record into a PublicItem dataclass for the API layer.

    Sorts the item's options by label (A→B→C→D) before extracting their
    display text, ensuring the client always receives options in a consistent
    order regardless of how the DB returns them. Handles both string labels
    and enum label values via the isinstance guard.

    Args:
        db_item: A Prisma Item record with its options relation included.

    Returns:
        A PublicItem containing the item ID, skill, question stem, ordered
        option texts, and optional figure URL and reference string.
    """
    # Order options by label A..D
    options = sorted(
        db_item.options,
        key=lambda o: o.label if isinstance(o.label, str) else o.label.name,
    )
    return PublicItem(
        item_id=db_item.id,
        skill=db_item.moduleId,
        stem=db_item.stem,
        options=[opt.text for opt in options],
        figure_url=getattr(db_item, "figureUrl", None),
        reference=getattr(db_item, "reference", None),
    )


def _snapshot_payload(theta: dict[str, float], mastery: dict[str, bool]) -> str:
    """
    Build the JSON string persisted on Response.engineMasterySnapshot.
    Stores the current theta (ability estimate) per skill as floats.
    Returns a JSON string for Prisma compatibility.
    """
    import json
    snapshot = {skill: float(theta[skill]) for skill in mastery.keys()}
    return json.dumps(snapshot)


def _history_by_concept(
    responses: Iterable[_ResponseLike],
    concepts: Iterable[str],
) -> dict[str, list[tuple[int, TestItem]]]:
    """
    Turn an enrollment's past responses into (response, TestItem) pairs per concept,
    the evidence each concept's theta is estimated from.

    Only the latest response to each item counts: answering the same question
    again is not independent evidence, and the latest answer best reflects what
    the student knows now. Responses to items outside `concepts`, or to items
    without IRT parameters (which are never put in pools either), are skipped.

    Args:
        responses: Response records with item included, oldest first.
        concepts:  The concepts to build histories for.
    """
    latest: dict[str, _ResponseLike] = {}
    for r in responses:  # oldest first, so a later response replaces an earlier one
        latest[r.itemId] = r

    history: dict[str, list[tuple[int, TestItem]]] = {c: [] for c in concepts}
    for r in latest.values():
        it = r.item
        if it is None or it.moduleId not in history:
            continue
        if it.irtA is None or it.irtB is None or it.irtC is None:
            continue
        ti = _make_test_item(a=float(it.irtA), b=float(it.irtB), c=float(it.irtC))
        history[it.moduleId].append((1 if r.isCorrect else 0, ti))
    return history


def estimate_thetas(
    responses: Iterable[_ResponseLike],
    concepts: Iterable[str],
    prior_mu: float | None = None,
    prior_sigma2: float | None = None,
) -> dict[str, float]:
    """
    Estimate theta per concept from an enrollment's responses alone, as
    init_attempt and step_attempt do, without any item pool or quiz.

    Used to recompute stored Theta rows (studycat_service.scripts.recompute_thetas).

    Args:
        responses:    Response records with item included, oldest first.
        concepts:     Concepts to estimate; one with no responses gets prior_mu.
        prior_mu:     Normal prior mean; settings.prior_mu if None.
        prior_sigma2: Normal prior variance; settings.prior_sigma2 if None.
    """
    concepts = list(concepts)
    model = build_multidim_model(
        concepts=concepts,
        pools_by_concept={},
        prior_mu=settings.prior_mu if prior_mu is None else prior_mu,
        prior_sigma2=settings.prior_sigma2 if prior_sigma2 is None else prior_sigma2,
        mastery_thresholds={},
    )
    for skill, pairs in _history_by_concept(responses, concepts).items():
        model.models[skill].record_responses(pairs)
    return {skill: uni.get_theta() for skill, uni in model.models.items()}


async def _build_model_from_history(
    attempt: Attempt,
    concepts: list[str],
    pools: dict[str, ItemPool],
    prior_mu: float,
    prior_sigma2: float,
    extra_responses: Iterable[_ResponseLike] = (),
) -> tuple[MultidimensionalModel, dict[str, float]]:
    """
    Build the model for an attempt and estimate each concept's theta from the
    enrollment's full response history.

    Theta is always the estimate from the global prior plus every response the
    student has given to items in that concept, across all attempts and quizzes,
    including the current attempt's. Nothing stored from an earlier request is
    used as a starting point, so a response is never counted twice and requests
    that overlap (e.g. two open attempts) cannot overwrite each other's evidence.
    Theta rows in the DB are a cache of this estimate, written by step_attempt.

    Args:
        attempt:         The Attempt the model is for.
        concepts:        Concepts to model: the quiz's whole scope, including
                         concepts with no items left to ask.
        pools:           Items still available to ask, per concept.
        prior_mu:        Normal prior mean.
        prior_sigma2:    Normal prior variance.
        extra_responses: Responses not yet in the DB to count as well.

    Returns:
        The model, with each concept's theta and mastery flag set, and the
        mastery thresholds it was built with.
    """
    quiz_modules = await repo.get_quiz_modules(attempt.quizId)
    module_thresholds = {qm.moduleId: qm.masteryThreshold for qm in quiz_modules}
    thr = {c: module_thresholds[c] for c in concepts}

    model = build_multidim_model(
        concepts=concepts,
        pools_by_concept=pools,
        prior_mu=prior_mu,
        prior_sigma2=prior_sigma2,
        mastery_thresholds=thr,
    )

    responses = await repo.list_responses_for_enrollment(attempt.enrollmentId, concepts)
    history = _history_by_concept([*responses, *extra_responses], concepts)
    for skill, pairs in history.items():
        model.models[skill].record_responses(pairs)

    return model, thr


async def _filter_repeat_correct_items(
    attempt: Attempt,
    items: list[Item],
) -> list[Item] | None:
    """
    If quiz does NOT allow repeats, remove items that this student
    has previously answered correctly on this quiz.
    """
    quiz = await repo.get_quiz(attempt.quizId)

    # If repeats allowed, no filtering
    if not quiz or getattr(quiz, "repeatCorrectQuestions", True):
        return items

    # Get all previously correct item IDs for this student + quiz
    correct_item_ids = await repo.get_correct_item_ids_for_enrollment_and_quiz(
        enrollment_id=attempt.enrollmentId,
        quiz_id=attempt.quizId,
    )

    if not correct_item_ids:
        return items

    filtered = [it for it in items if it.id not in correct_item_ids]

    # if no unanswered items remain, no items will be returned
    if not filtered:
        return None

    return filtered


# ---- Orchestration -----------------------------------------------------------

async def init_attempt(
    attempt_id: str,
    modules: list[str] | None,
    prior_mu: float | None,
    prior_sigma2: float | None
) -> tuple[dict[str, float], PublicItem | None]:
    """
    Initialise an attempt and select the first item to present to the student.

    Loads the attempt and its eligible items from the DB, builds per-concept
    ItemPools, constructs the MultidimensionalModel, estimates theta from the
    enrollment's full response history (see _build_model_from_history), and
    selects the first item using the maximum information criterion.

    If modules is provided, the model is scoped to only those concepts;
    otherwise all concepts present in the item pool are used. prior_mu and
    prior_sigma2 override the configured defaults when provided, allowing
    callers to customise the Bayesian prior per attempt.

    Args:
        attempt_id:   Primary key of the Attempt record to initialise.
        modules:      Optional list of concept/module IDs to restrict the
                      session to. Pass None to include all concepts available
                      in the quiz's item pool.
        prior_mu:     Optional override for the Normal prior mean. Falls back
                      to settings.prior_mu when None.
        prior_sigma2: Optional override for the Normal prior variance. Falls
                      back to settings.prior_sigma2 when None.

    Returns:
        A tuple of:
          - theta:     Dict mapping each concept to its current ability
                       estimate, from the enrollment's past responses; prior_mu
                       for a concept with none.
          - next_item: The first PublicItem to show the student, or None if
                       no eligible items exist for this quiz.

    Raises:
        ValueError: If attempt_id does not correspond to a known Attempt record.
    """
    attempt = await repo.get_attempt(attempt_id)
    if not attempt:
        raise ValueError("Unknown attempt_id")

    eligible = await repo.list_eligible_items_for_quiz(attempt.quizId)
    # The quiz's scope, including concepts whose items have all been answered correctly
    all_concepts, _, _, _ = _build_item_pools(eligible)

    items = await _filter_repeat_correct_items(attempt, eligible)

    # A resumed attempt already has responses; never present an item it has answered
    if items:
        seen_ids = {r.itemId for r in await repo.list_responses(attempt_id)}
        items = [q for q in items if q.id not in seen_ids]

    if not items:
        # Nothing to ask
        return {}, None

    _, pools, _, _ = _build_item_pools(items)

    # Scope modules if provided; else use the quiz's concepts
    effective_concepts = modules or all_concepts

    model, _ = await _build_model_from_history(
        attempt,
        concepts=effective_concepts,
        pools=pools,
        prior_mu=prior_mu if prior_mu is not None else settings.prior_mu,
        prior_sigma2=prior_sigma2 if prior_sigma2 is not None else settings.prior_sigma2,
    )

    # Still offer a first item from concepts mastered in earlier attempts: an attempt
    # that ends before asking anything shows the student an empty results page. The
    # first answer's step reports MASTERED if the student is still above threshold.
    for uni in model.models.values():
        uni.mastery_reached = False

    # Choose first item
    next_item, chosen_skill = choose_next_item(model)
    if not next_item:
        return {}, None

    # Initial thetas (no responses yet)
    theta = {skill: uni.get_theta() for skill, uni in model.models.items()}

    # Return a public payload based on DB item object
    # Find DB item by matching IRT parameters since TestItem objects may not be identical
    public = None
    if next_item:
        # Find the matching DB item by IRT parameters
        for item in items:
            if (item.irtA is not None and item.irtB is not None and item.irtC is not None and
                abs(float(item.irtA) - next_item.a) < 0.001 and
                abs(float(item.irtB) - next_item.b) < 0.001 and
                abs(float(item.irtC) - next_item.c) < 0.001):
                public = _public_item_payload(item)
                break

    return theta, public


async def step_attempt(
    attempt_id: str,
    response_id: str,
    item_id: str | None = None,
    answer_index: int | None = None
) -> tuple[dict[str, float], dict[str, bool], PublicItem | None, bool, bool]:
    """
    Process a response and return the next item.

    Args:
        attempt_id: Unique identifier for the attempt
        response_id: ID of the Response record created by Core Backend
        item_id: Fallback item ID if Response lookup fails
        answer_index: Fallback answer index if Response lookup fails

    Returns:
        Tuple of (theta values, mastery values, next item, is_finished, all_mastered)
    """
    attempt = await repo.get_attempt(attempt_id)
    if not attempt:
        raise ValueError("Unknown attempt_id")

    eligible = await repo.list_eligible_items_for_quiz(attempt.quizId)
    # Theta is estimated for the quiz's whole scope, including concepts with no items
    # left to ask, so the concept of an item that was the last of its kind still updates
    concepts, _, _, _ = _build_item_pools(eligible)
    if not concepts:
        # Nothing in scope
        return {}, {}, None, True, False

    items = await _filter_repeat_correct_items(attempt, eligible) or []
    response = await repo.get_response_by_id(response_id)
    all_responses = await repo.list_responses(attempt_id)

    # Items still available to ask: not already asked in this attempt
    seen_ids = {r.itemId for r in all_responses}
    if response:
        seen_ids.add(response.itemId)

    items = [q for q in items if q.id not in seen_ids]
    _, pools, _, _ = _build_item_pools(items)

    used_response_id: str | None = None
    extra_responses: list[_ResponseLike] = []

    if response:
        # The response is in the DB, so it is part of the enrollment's history
        used_response_id = response.id
    elif item_id is not None and answer_index is not None:
        # Fallback: compute correctness without DB response
        db_item = await repo.get_item_by_id(item_id)
        if not db_item:
            raise ValueError("Unknown item_id")
        # Determine correct label from options
        correct_opt = next((o for o in db_item.options if o.isCorrect), None)
        if not correct_opt:
            raise ValueError("Item has no correct option in DB")
        is_correct = (_label_from_index(answer_index) == correct_opt.label)
        extra_responses.append(
            SimpleNamespace(itemId=db_item.id, isCorrect=is_correct, item=db_item)
        )
    else:
        # No response to apply (first step after init)
        pass

    model, thr = await _build_model_from_history(
        attempt,
        concepts=concepts,
        pools=pools,
        prior_mu=settings.prior_mu,
        prior_sigma2=settings.prior_sigma2,
        extra_responses=extra_responses,
    )

    # Compute current theta and naive mastery
    theta = {s: m.get_theta() for s, m in model.models.items()}
    mastery = {s: (theta[s] > thr[s]) for s in theta}

    # Persist theta values to database
    for module_id, theta_value in theta.items():
        await repo.upsert_theta(attempt.enrollmentId, module_id, theta_value)

    # Persist snapshot onto the *latest* response if we found one
    if used_response_id:
        await repo.attach_engine_snapshot_to_response(
            used_response_id, snapshot=_snapshot_payload(theta=theta, mastery=mastery)
        )

    next_item = None

    if (len(all_responses) < attempt.fixedLengthN):
        # Pick next item
        next_item, chosen_skill = choose_next_item(model)

    # FINISH if no next item
    is_finished = next_item is None

    all_mastered = determine_all_mastered(model)

    # Build public payload
    next_public: PublicItem | None = None
    if next_item:
        # Find the matching DB item by IRT parameters since TestItem objects may not be identical
        for item in items:
            if (item.irtA is not None and item.irtB is not None and item.irtC is not None and
                abs(float(item.irtA) - next_item.a) < 0.001 and
                abs(float(item.irtB) - next_item.b) < 0.001 and
                abs(float(item.irtC) - next_item.c) < 0.001):
                next_public = _public_item_payload(item)
                break

    return theta, mastery, next_public, is_finished, all_mastered
