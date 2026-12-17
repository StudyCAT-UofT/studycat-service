"""
Recompute every stored Theta from the responses on record.

Theta rows are a cache of the estimate init_attempt and step_attempt make from
an enrollment's full response history (see estimate_thetas below). Rows
written by earlier versions of the service are wrong: some ignored every
response and kept the prior, others counted responses more than once. This
script recomputes each one the way the service now does.

For each enrollment that has a Theta row or an attempt, it estimates theta for
every module it has a row for or has answered items in. A module with a row but
no responses gets the prior, as the service would write.

Dry run by default: prints what would change. Pass --apply to write.

Usage, from the studycat repo with the stack up:

    docker compose exec service python -m studycat_service.scripts.recompute_thetas
    docker compose exec service python -m studycat_service.scripts.recompute_thetas --apply
"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from collections.abc import Iterable

from ..config import settings
from ..db import repo
from ..db.client import db
from ..engine.adapter import build_multidim_model
from ..service.core import _history_by_concept, _ResponseLike

# Changes smaller than this are reported as unchanged and not written
TOLERANCE = 1e-6


def estimate_thetas(
    responses: Iterable[_ResponseLike],
    concepts: Iterable[str],
    prior_mu: float | None = None,
    prior_sigma2: float | None = None,
) -> dict[str, float]:
    """
    Estimate theta per concept from the given responses, as init_attempt and
    step_attempt do, without any item pool or quiz.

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


async def recompute(apply: bool, enrollment_id: str | None) -> None:
    where = {"enrollmentId": enrollment_id} if enrollment_id else {}
    stored: dict[str, dict[str, float]] = defaultdict(dict)
    for t in await db.theta.find_many(where=where):
        stored[t.enrollmentId][t.moduleId] = t.value
    enrollment_ids = set(stored)
    enrollment_ids |= {a.enrollmentId for a in await db.attempt.find_many(where=where)}

    changed = unchanged = created = 0
    for eid in sorted(enrollment_ids):
        responses = await db.response.find_many(
            where={"attempt": {"enrollmentId": eid}},
            order={"answeredAt": "asc"},
            include={"item": True},
        )
        answered = defaultdict(int)
        for r in responses:
            if r.item is not None:
                answered[r.item.moduleId] += 1

        modules = sorted(set(stored[eid]) | set(answered))
        if not modules:
            continue
        thetas = estimate_thetas(responses, modules)

        for module_id in modules:
            new = thetas[module_id]
            old = stored[eid].get(module_id)
            if old is not None and abs(old - new) < TOLERANCE:
                unchanged += 1
                continue
            if old is None:
                created += 1
            else:
                changed += 1
            old_text = "none" if old is None else f"{old:+.4f}"
            print(
                f"enrollment {eid}  module {module_id}  "
                f"{old_text} -> {new:+.4f}  ({answered[module_id]} responses)"
            )
            if apply:
                await repo.upsert_theta(eid, module_id, new)

    print(
        f"\n{len(enrollment_ids)} enrollment(s): {changed} theta(s) to update, "
        f"{created} to create, {unchanged} already correct."
    )
    if apply:
        print("Written.")
    if not apply and (changed or created):
        print("Dry run: nothing written. Pass --apply to write.")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    parser.add_argument("--apply", action="store_true", help="write the recomputed values")
    parser.add_argument("--enrollment", help="only this enrollment id")
    args = parser.parse_args()

    await db.connect()
    try:
        await recompute(apply=args.apply, enrollment_id=args.enrollment)
    finally:
        await db.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
