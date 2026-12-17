"""
Tests for service/core.py - label helpers, snapshot payload, public item
payload, init_attempt, and step_attempt.

The orchestration tests (init_attempt, step_attempt) mock every repo call so
the tests run without a database and focus purely on the logic inside core.py.
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from studycat_service.service.core import _index_from_label, _label_from_index

# ---------------------------------------------------------------------------
# _label_from_index / _index_from_label
# ---------------------------------------------------------------------------

def test_label_from_index_valid():
    """Test valid index to label conversions."""
    assert _label_from_index(0) == "A"
    assert _label_from_index(1) == "B"
    assert _label_from_index(2) == "C"
    assert _label_from_index(3) == "D"


def test_label_from_index_out_of_range():
    """Test that out-of-range indices raise IndexError."""
    with pytest.raises(IndexError):
        _label_from_index(4)


def test_index_from_label_valid():
    """Test valid label to index conversions."""
    assert _index_from_label("A") == 0
    assert _index_from_label("B") == 1
    assert _index_from_label("C") == 2
    assert _index_from_label("D") == 3


# ---------------------------------------------------------------------------
# _snapshot_payload
# ---------------------------------------------------------------------------

class TestSnapshotPayload:
    """
    _snapshot_payload serialises current theta values to a JSON string that is
    stored on Response.engineMasterySnapshot. The format must be compatible
    with the existing data in the database (float values keyed by skill name,
    scoped to the mastery dict's keys only).
    """
    def test_returns_valid_json(self):
        """
        The return value must be a string that json.loads can parse into a
        dict without raising an exception. Uses two skills to confirm the
        serialiser handles multiple entries correctly.
        """
        from studycat_service.service.core import _snapshot_payload

        parsed = json.loads(_snapshot_payload(
            {"math": 0.75, "reading": -0.3},
            {"math": True, "reading": False},
        ))
        assert isinstance(parsed, dict)

    def test_values_are_floats(self):
        """
        Each value in the snapshot must be a Python float (not a bool or int),
        matching the existing data format described in the source comment.
        Checks a single skill whose boolean mastery flag True should have been
        converted to float(theta) rather than stored as 1.0 from the bool.
        """
        from studycat_service.service.core import _snapshot_payload

        parsed = json.loads(_snapshot_payload({"math": 1.2}, {"math": True}))
        assert isinstance(parsed["math"], float)

    def test_only_mastery_keys_included(self):
        """
        The snapshot is scoped to the skills in the mastery dict, not the full
        theta dict. If theta contains an extra skill that mastery does not,
        that skill must be absent from the output. This prevents stale or
        out-of-scope skills from leaking into the snapshot stored on the
        response record.
        """
        from studycat_service.service.core import _snapshot_payload

        parsed = json.loads(_snapshot_payload(
            {"math": 0.5, "extra_skill": 1.0},
            {"math": True},
        ))
        assert "extra_skill" not in parsed
        assert "math" in parsed


# ---------------------------------------------------------------------------
# _public_item_payload
# ---------------------------------------------------------------------------

class TestPublicItemPayload:
    """
    _public_item_payload converts a Prisma DB Item record into a PublicItem
    dataclass suitable for sending to the frontend. Tests cover field mapping,
    option ordering, and option text extraction.
    """
    def _make_db_item(self):
        """
        Build a mock DB item with four options labelled A-D stored in
        non-alphabetical dict order to test that the sort is applied.
        """
        item = MagicMock()
        item.id        = "item-abc"
        item.moduleId  = "math"
        item.stem      = "What is 2+2?"
        item.figureUrl = "https://example.com/fig.png"
        item.reference = "Chapter 3"
        options = []
        for label, text in [("A", "1"), ("B", "4"), ("C", "3"), ("D", "2")]:
            opt = MagicMock()
            opt.label = label
            opt.text  = text
            options.append(opt)
        item.options = options
        return item

    def test_fields_mapped_correctly(self):
        """
        All scalar fields on the DB item (id, moduleId, stem, figureUrl,
        reference) must be mapped to the correct attributes of the returned
        PublicItem dataclass. Checks each field individually so a renaming
        regression points directly to the affected attribute.
        """
        from studycat_service.service.core import _public_item_payload

        result = _public_item_payload(self._make_db_item())
        assert result.item_id    == "item-abc"
        assert result.skill      == "math"
        assert result.stem       == "What is 2+2?"
        assert result.figure_url == "https://example.com/fig.png"
        assert result.reference  == "Chapter 3"

    def test_options_ordered_a_to_d(self):
        """
        The options list in the PublicItem must always be sorted A→B→C→D
        regardless of the order the DB returns them. The mock stores options
        in A-D order already; the test checks the text values that correspond
        to that label order are ["1", "4", "3", "2"].
        """
        from studycat_service.service.core import _public_item_payload

        result = _public_item_payload(self._make_db_item())
        assert result.options == ["1", "4", "3", "2"]

    def test_options_contain_only_text(self):
        """
        The options list must contain plain strings (the display text), not
        option objects or labels. Iterates every element to confirm no mock
        objects or label values were accidentally included.
        """
        from studycat_service.service.core import _public_item_payload

        result = _public_item_payload(self._make_db_item())
        for opt in result.options:
            assert isinstance(opt, str)


# ---------------------------------------------------------------------------
# Orchestration helpers
# ---------------------------------------------------------------------------

CORE_REPO = "studycat_service.service.core.repo"


def _patch_repo(
    *,
    attempt,
    eligible,
    quiz_modules,
    history=(),
    attempt_responses=(),
    response=None,
    quiz=None,
    correct_item_ids=(),
):
    """
    Patch every repo call init_attempt and step_attempt make, returning the
    ExitStack and a dict of the mocks by repo function name.

    history is the enrollment's full response history (all attempts), as
    list_responses_for_enrollment returns it; attempt_responses is the current
    attempt's responses, as list_responses returns them. get_thetas_for_enrollment
    is patched only so tests can assert it is never used.
    """
    from contextlib import ExitStack

    mocks = {
        "get_attempt": AsyncMock(return_value=attempt),
        "list_eligible_items_for_quiz": AsyncMock(return_value=list(eligible)),
        "get_quiz_modules": AsyncMock(return_value=list(quiz_modules)),
        "list_responses_for_enrollment": AsyncMock(return_value=list(history)),
        "list_responses": AsyncMock(return_value=list(attempt_responses)),
        "get_response_by_id": AsyncMock(return_value=response),
        "get_quiz": AsyncMock(
            return_value=quiz if quiz is not None else MagicMock(repeatCorrectQuestions=True)
        ),
        "get_correct_item_ids_for_enrollment_and_quiz": AsyncMock(
            return_value=set(correct_item_ids)
        ),
        "get_thetas_for_enrollment": AsyncMock(return_value={}),
        "upsert_theta": AsyncMock(),
        "attach_engine_snapshot_to_response": AsyncMock(),
    }
    stack = ExitStack()
    for name, mock in mocks.items():
        stack.enter_context(patch(f"{CORE_REPO}.{name}", mock))
    return stack, mocks


def _items(make_db_item, n, module_id="math"):
    """n items in one module with spread-out difficulties and distinct ids."""
    return [
        make_db_item(module_id=module_id, item_id=f"{module_id}-{k}", b=-1.5 + 0.4 * k)
        for k in range(n)
    ]


# ---------------------------------------------------------------------------
# init_attempt
# ---------------------------------------------------------------------------

class TestInitAttempt:
    """
    init_attempt loads the attempt and eligible items from the DB, builds the
    IRT model with theta estimated from the enrollment's response history, and
    returns the initial theta dict and the first item to show the student.

    All repo calls are mocked so tests run without a database.
    """
    @pytest.mark.asyncio
    async def test_returns_theta_and_public_item(
        self,
        make_db_item,
        make_quiz_module,
        make_attempt
        ):
        """
        Happy-path: given a valid attempt, one eligible item, no response
        history, and a quiz module, init_attempt should return theta at the
        prior (0.0) for 'math' and a PublicItem whose skill is 'math'.
        """
        from studycat_service.service.core import init_attempt

        stack, _ = _patch_repo(
            attempt=make_attempt(),
            eligible=[make_db_item()],
            quiz_modules=[make_quiz_module()],
        )
        with stack:
            theta, public = await init_attempt("attempt1", ["math"], None, None)

        assert theta == {"math": 0.0}
        assert public is not None
        assert public.skill == "math"

    @pytest.mark.asyncio
    async def test_theta_estimated_from_history(
        self,
        make_db_item,
        make_quiz_module,
        make_attempt,
        make_response,
        ):
        """
        Correct answers in earlier attempts must raise the initial theta above
        the prior, without consulting the stored Theta rows: they are only a
        cache of this estimate.
        """
        from studycat_service.service.core import init_attempt

        items = _items(make_db_item, 6)
        history = [make_response(f"r{k}", items[k], is_correct=True) for k in range(3)]
        stack, mocks = _patch_repo(
            attempt=make_attempt(),
            eligible=items,
            quiz_modules=[make_quiz_module(threshold=3.0)],
            history=history,
        )
        with stack:
            theta, public = await init_attempt("attempt1", None, None, None)

        assert theta["math"] > 0.0
        assert public is not None
        mocks["get_thetas_for_enrollment"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_concept_mastered_earlier_still_offers_first_item(
        self,
        make_db_item,
        make_quiz_module,
        make_attempt,
        make_response,
        ):
        """
        If the student's history already puts them over the threshold,
        init_attempt must still return a first item: an attempt that finishes
        before asking anything shows the student an empty results page.
        """
        from studycat_service.service.core import init_attempt

        items = _items(make_db_item, 8)
        history = [make_response(f"r{k}", items[k], is_correct=True) for k in range(5)]
        stack, _ = _patch_repo(
            attempt=make_attempt(),
            eligible=items,
            quiz_modules=[make_quiz_module(threshold=0.1)],
            history=history,
        )
        with stack:
            theta, public = await init_attempt("attempt1", None, None, None)

        assert theta["math"] > 0.1
        assert public is not None

    @pytest.mark.asyncio
    async def test_no_items_returns_empty(self, make_attempt):
        """
        If list_eligible_items_for_quiz returns an empty list, there are no
        items to ask and no model to build. init_attempt should return an
        empty theta dict and None for the public item without raising an
        exception.
        """
        from studycat_service.service.core import init_attempt

        stack, _ = _patch_repo(attempt=make_attempt(), eligible=[], quiz_modules=[])
        with stack:
            theta, public = await init_attempt("attempt1", None, None, None)

        assert theta  == {}
        assert public is None

    @pytest.mark.asyncio
    async def test_resumed_attempt_skips_answered_items(
        self,
        make_db_item,
        make_quiz_module,
        make_attempt,
        make_response,
        ):
        """
        Re-initialising an attempt that already has responses (the student
        left and came back) must not present an item answered earlier in the
        attempt, even when that item is the most informative one. Here the
        answered item has difficulty 0.0 (most informative at theta 0), so
        without the filter it would be chosen again.
        """
        from studycat_service.service.core import init_attempt

        answered = make_db_item(item_id="answered", b=0.0)
        fresh = make_db_item(item_id="fresh", b=2.5)
        prior = make_response("r1", answered)

        stack, _ = _patch_repo(
            attempt=make_attempt(),
            eligible=[answered, fresh],
            quiz_modules=[make_quiz_module()],
            history=[prior],
            attempt_responses=[prior],
        )
        with stack:
            _, public = await init_attempt("attempt1", ["math"], 0.0, 1.0)

        assert public is not None
        assert public.item_id == "fresh"

    @pytest.mark.asyncio
    async def test_resumed_attempt_with_every_item_answered_returns_empty(
        self,
        make_db_item,
        make_attempt,
        make_response,
        ):
        """
        If every eligible item has already been answered in the attempt there
        is nothing left to present, so init_attempt returns no item rather
        than repeating one.
        """
        from studycat_service.service.core import init_attempt

        answered = make_db_item(item_id="answered")
        prior = make_response("r1", answered)
        prior.itemId = "answered"

        with patch("studycat_service.service.core.repo.get_attempt",
                   new_callable=AsyncMock,
                   return_value=make_attempt()), \
             patch("studycat_service.service.core.repo.list_eligible_items_for_quiz",
                   new_callable=AsyncMock,
                   return_value=[answered]), \
             patch("studycat_service.service.core.repo.list_responses",
                   new_callable=AsyncMock,
                   return_value=[prior]), \
             patch("studycat_service.service.core.repo.get_quiz",
                   new_callable=AsyncMock,
                   return_value=MagicMock(repeatCorrectQuestions=True)):

            theta, public = await init_attempt("attempt1", None, None, None)

        assert theta == {}
        assert public is None

    @pytest.mark.asyncio
    async def test_unknown_attempt_raises(self):
        """
        If get_attempt returns None the attempt_id does not exist in the DB.
        init_attempt should raise ValueError with a message containing
        'Unknown attempt_id' so callers can return an appropriate HTTP 404.
        """
        from studycat_service.service.core import init_attempt

        with patch(f"{CORE_REPO}.get_attempt", new_callable=AsyncMock, return_value=None):
            with pytest.raises(ValueError, match="Unknown attempt_id"):
                await init_attempt("bad", None, None, None)


# ---------------------------------------------------------------------------
# step_attempt
# ---------------------------------------------------------------------------

class TestStepAttempt:
    """
    step_attempt estimates theta from the enrollment's full response history
    (which includes the response just recorded), persists theta and a
    snapshot, and returns the next item (or signals completion).

    All repo calls are mocked. Responses carry the itemId of their item, as
    real Response rows do, so the "already asked" filter behaves as in
    production.
    """

    async def _step(self, make_attempt, make_quiz_module, *, eligible, history,
                    attempt_responses=None, fixed_length=10, threshold=3.0, **kw):
        """Run step_attempt on the last response of attempt_responses (default: history)."""
        from studycat_service.service.core import step_attempt

        if attempt_responses is None:
            attempt_responses = history
        current = attempt_responses[-1]
        stack, mocks = _patch_repo(
            attempt=make_attempt(fixed_length=fixed_length),
            eligible=eligible,
            quiz_modules=[make_quiz_module(threshold=threshold)],
            history=history,
            attempt_responses=attempt_responses,
            response=current,
            **kw,
        )
        with stack:
            result = await step_attempt("attempt1", current.id)
        return result, mocks

    @pytest.mark.asyncio
    @pytest.mark.parametrize("n_answered", [1, 3, 5])
    async def test_correct_responses_increase_theta(
        self, make_db_item, make_quiz_module, make_attempt, make_response, n_answered
        ):
        """
        Regression: the answered item is removed from the pool of items left
        to ask, and theta used to be updated only through that pool, so it
        stayed at the prior however the student answered. Correct answers
        must raise theta above 0.0, and it must be persisted.
        """
        items = _items(make_db_item, 10)
        history = [make_response(f"r{k}", items[k], is_correct=True) for k in range(n_answered)]

        (theta, _, _, _, _), mocks = await self._step(
            make_attempt, make_quiz_module, eligible=items, history=history
        )

        assert theta["math"] > 0.0
        mocks["upsert_theta"].assert_any_await("enr1", "math", theta["math"])

    @pytest.mark.asyncio
    async def test_incorrect_responses_decrease_theta(
        self, make_db_item, make_quiz_module, make_attempt, make_response
        ):
        """Incorrect answers must lower theta below the prior."""
        items = _items(make_db_item, 10)
        history = [make_response(f"r{k}", items[k], is_correct=False) for k in range(3)]

        (theta, _, _, _, _), _ = await self._step(
            make_attempt, make_quiz_module, eligible=items, history=history
        )

        assert theta["math"] < 0.0

    @pytest.mark.asyncio
    async def test_theta_does_not_depend_on_attempt_boundaries(
        self, make_db_item, make_quiz_module, make_attempt, make_response
        ):
        """
        The same history must give the same theta whether its responses were
        all in this attempt or mostly in earlier ones. Each response counts
        exactly once: none is counted again because an earlier step stored a
        theta that already included it.
        """
        items = _items(make_db_item, 10)
        history = [
            make_response(f"r{k}", items[k], is_correct=k % 3 != 0) for k in range(6)
        ]

        (all_in_attempt, _, _, _, _), _ = await self._step(
            make_attempt, make_quiz_module, eligible=items, history=history
        )
        (last_in_attempt, _, _, _, _), mocks = await self._step(
            make_attempt, make_quiz_module, eligible=items, history=history,
            attempt_responses=history[-1:],
        )

        assert all_in_attempt["math"] == pytest.approx(last_in_attempt["math"])
        mocks["get_thetas_for_enrollment"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_only_latest_response_to_an_item_counts(
        self, make_db_item, make_quiz_module, make_attempt, make_response
        ):
        """
        An item answered wrong in an earlier attempt and right later counts
        once, as correct.
        """
        items = _items(make_db_item, 10)
        repeated = [
            make_response("old", items[0], is_correct=False),
            make_response("new", items[0], is_correct=True),
        ]
        once = [make_response("new", items[0], is_correct=True)]

        (theta_repeated, _, _, _, _), _ = await self._step(
            make_attempt, make_quiz_module, eligible=items, history=repeated,
            attempt_responses=repeated[-1:],
        )
        (theta_once, _, _, _, _), _ = await self._step(
            make_attempt, make_quiz_module, eligible=items, history=once,
        )

        assert theta_repeated["math"] == pytest.approx(theta_once["math"])

    @pytest.mark.asyncio
    async def test_last_item_of_a_concept_still_updates_theta(
        self, make_db_item, make_quiz_module, make_attempt, make_response
        ):
        """
        When the answered item was the last one left in scope, step_attempt
        must still estimate and persist theta for its concept before
        finishing, rather than returning early with no theta.
        """
        item = make_db_item()
        history = [make_response("r1", item, is_correct=True)]

        (theta, _, next_public, is_finished, _), mocks = await self._step(
            make_attempt, make_quiz_module, eligible=[item], history=history
        )

        assert theta["math"] > 0.0
        mocks["upsert_theta"].assert_any_await("enr1", "math", theta["math"])
        assert is_finished is True
        assert next_public is None

    @pytest.mark.asyncio
    async def test_no_crash_when_every_item_was_answered_correctly_before(
        self, make_db_item, make_quiz_module, make_attempt, make_response
        ):
        """
        With repeats of correct answers disabled and every item already
        answered correctly, the repeat filter leaves nothing to ask. Regression:
        it returns None, which step_attempt used to iterate over.
        """
        items = _items(make_db_item, 3)
        history = [make_response(f"r{k}", items[k], is_correct=True) for k in range(3)]

        (theta, _, next_public, is_finished, _), _ = await self._step(
            make_attempt, make_quiz_module, eligible=items, history=history,
            quiz=MagicMock(repeatCorrectQuestions=False),
            correct_item_ids={it.id for it in items},
        )

        assert theta["math"] > 0.0
        assert is_finished is True
        assert next_public is None

    @pytest.mark.asyncio
    async def test_concept_without_quiz_threshold_uses_model_default(
        self, make_db_item, make_quiz_module, make_attempt, make_response
        ):
        """
        An item in scope from a module with no QuizModule (e.g. an explicitly
        included item) gets the model's default threshold rather than raising
        KeyError, and mastery is reported against that same threshold.
        """
        from studycat_service.service.core import step_attempt

        math = _items(make_db_item, 3)
        reading = _items(make_db_item, 3, module_id="reading")
        current = make_response("r1", reading[0], is_correct=True)
        stack, _ = _patch_repo(
            attempt=make_attempt(),
            eligible=[*math, *reading],
            quiz_modules=[make_quiz_module("math")],
            history=[current],
            attempt_responses=[current],
            response=current,
        )
        with stack:
            theta, mastery, _, _, _ = await step_attempt("attempt1", "r1")

        assert set(theta) == {"math", "reading"}
        assert mastery["reading"] == (theta["reading"] > 1.0)

    @pytest.mark.asyncio
    async def test_next_item_is_not_one_already_asked(
        self, make_db_item, make_quiz_module, make_attempt, make_response
        ):
        """The next item must come from the items not yet asked in this attempt."""
        items = _items(make_db_item, 4)
        history = [make_response(f"r{k}", items[k], is_correct=True) for k in range(3)]

        (_, _, next_public, is_finished, _), _ = await self._step(
            make_attempt, make_quiz_module, eligible=items, history=history
        )

        assert is_finished is False
        assert next_public.item_id == items[3].id

    @pytest.mark.asyncio
    async def test_finished_when_response_count_equals_fixed_length(
        self, make_db_item, make_quiz_module, make_attempt, make_response
        ):
        """
        When the number of recorded responses equals fixedLengthN, step_attempt
        must not select another item and must return is_finished=True with
        next_public=None, even when items remain in the pool.
        """
        items = _items(make_db_item, 4)
        history = [make_response("r1", items[0], is_correct=True)]

        (_, _, next_public, is_finished, _), _ = await self._step(
            make_attempt, make_quiz_module, eligible=items, history=history, fixed_length=1
        )

        assert is_finished is True
        assert next_public is None

    @pytest.mark.asyncio
    async def test_snapshot_persisted_for_response(
        self, make_db_item, make_quiz_module, make_attempt, make_response
        ):
        """
        After processing a response, step_attempt must call
        attach_engine_snapshot_to_response exactly once, for that response,
        with the theta it returned.
        """
        items = _items(make_db_item, 4)
        history = [make_response("r1", items[0], is_correct=True)]

        (theta, _, _, _, _), mocks = await self._step(
            make_attempt, make_quiz_module, eligible=items, history=history
        )

        mocks["attach_engine_snapshot_to_response"].assert_awaited_once()
        args, kwargs = mocks["attach_engine_snapshot_to_response"].await_args
        assert args[0] == "r1"
        assert json.loads(kwargs["snapshot"]) == pytest.approx(theta)

    @pytest.mark.asyncio
    async def test_unknown_attempt_raises(self):
        """
        If get_attempt returns None, step_attempt should raise ValueError with
        'Unknown attempt_id' before touching any other repo method. This
        mirrors init_attempt's behaviour and ensures callers receive a clear
        error they can map to an HTTP 404 rather than a downstream AttributeError.
        """
        from studycat_service.service.core import step_attempt

        with patch(f"{CORE_REPO}.get_attempt", new_callable=AsyncMock, return_value=None):
            with pytest.raises(ValueError, match="Unknown attempt_id"):
                await step_attempt("bad", "resp1")


# ---------------------------------------------------------------------------
# estimate_thetas
# ---------------------------------------------------------------------------

class TestEstimateThetas:
    """
    estimate_thetas is what recompute_thetas writes, so it must agree with the
    theta step_attempt persists for the same history.
    """

    @pytest.mark.asyncio
    async def test_matches_step_attempt(
        self, make_db_item, make_quiz_module, make_attempt, make_response
        ):
        from studycat_service.scripts.recompute_thetas import estimate_thetas
        from studycat_service.service.core import step_attempt

        items = _items(make_db_item, 8)
        history = [make_response(f"r{k}", items[k], is_correct=k != 2) for k in range(5)]
        stack, _ = _patch_repo(
            attempt=make_attempt(),
            eligible=items,
            quiz_modules=[make_quiz_module(threshold=3.0)],
            history=history,
            attempt_responses=history,
            response=history[-1],
        )
        with stack:
            theta, _, _, _, _ = await step_attempt("attempt1", history[-1].id)

        assert estimate_thetas(history, ["math"]) == pytest.approx(theta)

    def test_concept_without_responses_gets_prior(self):
        from studycat_service.scripts.recompute_thetas import estimate_thetas

        assert estimate_thetas([], ["math"]) == {"math": 0.0}
