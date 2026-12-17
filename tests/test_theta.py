"""
Tests for theta growth

Theta growth tests confirm that the Bayesian MAP estimator moves in the
correct direction after correct and incorrect responses.
"""
from __future__ import annotations

from adaptivetesting.models import ItemPool


class TestThetaGrowth:
    """
    Theta (ability estimate) should rise after correct responses and fall
    after incorrect ones.

    All tests use the pool_items fixture to retrieve the exact TestItem
    references held by the pool. This is required because ItemPool.delete_item
    uses list.index() (identity comparison), so passing an externally
    constructed item with identical parameters would raise a ValueError.
    """

    def _fresh_model(self, pool_items, mu=0.0, sigma2=1.0, threshold=2.0):
        """
        Build a single-concept model with three items at b=-1, 0, +1 and
        return it together with the live pool references.
        """
        from studycat_service.engine.adapter import _make_test_item, build_multidim_model

        items = [
            _make_test_item(a=1.0, b=-1.0, c=0.2),
            _make_test_item(a=1.0, b=0.0,  c=0.2),
            _make_test_item(a=1.0, b=1.0,  c=0.2),
        ]
        model = build_multidim_model(
            concepts=["math"],
            pools_by_concept={"math": ItemPool(items)},
            prior_mu=mu,
            prior_sigma2=sigma2,
            mastery_thresholds={"math": threshold},
        )
        # Retrieve references that actually live inside the pool.
        # ItemPool.delete_item uses list.index() (identity check), so we must
        # use these objects, not the originals passed into ItemPool().
        return model, pool_items(model.models["math"])

    def test_correct_response_increases_theta(self, pool_items):
        """
        After a single correct response, theta should be strictly greater than
        its starting value. Uses the easiest item (b=-1) against a student
        starting at mu=0 so the likelihood update clearly favours a higher
        ability. Asserts theta_after > theta_before with a descriptive failure
        message showing the actual values.
        """
        model, items = self._fresh_model(pool_items)
        theta_before = model.models["math"].get_theta()
        model.models["math"].record_response(1, items[0])
        theta_after = model.models["math"].get_theta()
        assert theta_after > theta_before, (
            f"Expected theta to increase after correct response, "
            f"got {theta_before} -> {theta_after}"
        )

    def test_incorrect_response_decreases_or_stays_theta(self, pool_items):
        """
        After a single incorrect response on a hard item (b=+1), theta should
        be less than or equal to its starting value. Starts with mu=1.0 so
        there is enough room above the prior mean to observe a meaningful
        downward movement. The test accepts 'stays equal' because the prior
        can dampen the update when the starting theta is already high.
        """
        model, items = self._fresh_model(pool_items, mu=1.0)
        theta_before = model.models["math"].get_theta()
        model.models["math"].record_response(0, items[2])  # hard item, wrong
        theta_after = model.models["math"].get_theta()
        assert theta_after <= theta_before, (
            f"Expected theta to decrease or stay after incorrect response, "
            f"got {theta_before} -> {theta_after}"
        )

    def test_multiple_correct_responses_converge_upward(self, pool_items):
        """
        Answering all three items correctly in sequence should move theta
        strictly above its initial value. Tests the cumulative update path
        — each call to record_response removes the item from the pool and
        re-estimates theta from the growing response history.
        """
        model, items = self._fresh_model(pool_items)
        theta_start = model.models["math"].get_theta()
        for item in items:
            model.models["math"].record_response(1, item)
        assert model.models["math"].get_theta() > theta_start

    def test_multiple_incorrect_responses_converge_downward(self, pool_items):
        """
        Answering all three items incorrectly in sequence should move theta
        strictly below its initial value.
        """
        model, items = self._fresh_model(pool_items, mu=0.5)
        theta_start = model.models["math"].get_theta()
        for item in items:
            model.models["math"].record_response(0, item)
        assert model.models["math"].get_theta() < theta_start


class TestRecordResponses:
    """
    record_responses estimates theta from responses given earlier (possibly to
    items that are no longer in the pool) without touching the pool.
    """

    def _model(self, threshold=2.0):
        from studycat_service.engine.adapter import _make_test_item, build_multidim_model

        pool = [_make_test_item(a=1.0, b=0.5, c=0.2)]
        return build_multidim_model(
            concepts=["math"],
            pools_by_concept={"math": ItemPool(pool)},
            prior_mu=0.0,
            prior_sigma2=1.0,
            mastery_thresholds={"math": threshold},
        ).models["math"]

    def _responses(self, correct):
        from studycat_service.engine.adapter import _make_test_item

        difficulties = [-1.0, 0.0, 1.0][: len(correct)]
        return [
            (r, _make_test_item(a=1.0, b=b, c=0.2))
            for r, b in zip(correct, difficulties, strict=True)
        ]

    def test_matches_recording_the_same_responses(self, pool_items):
        """
        Recording responses together gives the same theta as recording them
        one by one: the estimate depends only on the responses, not on how
        they were fed in.
        """
        from studycat_service.engine.adapter import build_multidim_model

        responses = self._responses([1, 0, 1])
        together = self._model()
        together.record_responses(responses)

        one_by_one = build_multidim_model(
            concepts=["math"],
            pools_by_concept={"math": ItemPool([ti for _, ti in responses])},
            prior_mu=0.0,
            prior_sigma2=1.0,
            mastery_thresholds={"math": 2.0},
        ).models["math"]
        for (r, _), ti in zip(responses, pool_items(one_by_one), strict=True):
            one_by_one.record_response(r, ti)

        assert together.get_theta() == one_by_one.get_theta()

    def test_pool_is_untouched(self, pool_items):
        """The items need not be in the pool, and the pool keeps its items."""
        model = self._model()
        before = pool_items(model)
        model.record_responses(self._responses([1, 1]))
        assert pool_items(model) == before

    def test_no_responses_keeps_prior(self):
        model = self._model()
        model.record_responses([])
        assert model.get_theta() == 0.0
        assert model.mastery_reached is False

    def test_sets_mastery_from_final_theta(self):
        model = self._model(threshold=0.1)
        model.record_responses(self._responses([1, 1, 1]))
        assert model.get_theta() > 0.1
        assert model.mastery_reached is True
