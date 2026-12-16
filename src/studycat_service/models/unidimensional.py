from typing import Any

from adaptivetesting.implementations import TestAssembler
from adaptivetesting.math.estimators import BayesModal, NormalPrior
from adaptivetesting.math.item_selection import maximum_information_criterion
from adaptivetesting.models import ItemPool, ItemSelectionException, TestItem
from adaptivetesting.services import IEstimator, ItemSelectionStrategy


class UnidimensionalModel:
    """
    Wrapper around TestAssembler for a single unidimensional IRT skill.
    Lets you customize ability estimator and item selection strategy.

    Attributes:
        questions_left (bool):
            Whether or not this model should continue asking questions.
            If the ItemPool is empty, False
        mastery_reached (bool):
            True if the theta value has surpassed the required mastery threshold.
        mastery_threshold (float):
            The value theta should reach to stop asking questions from this skill/concept.
        skill (str): The skill/concept this model is tracking
        adaptive_test (TestAssembler): A 3PL IRT model.
    """

    questions_left: bool = True
    mastery_reached: bool = False

    def __init__(
        self,
        skill: str,
        mastery_threshold: float,
        item_pool: ItemPool,
        initial_theta: float = 0.0,
        ability_estimator: type[IEstimator] = BayesModal,
        estimator_args: dict[str, Any] | None = None,
        item_selector: ItemSelectionStrategy = maximum_information_criterion,
        item_selector_args: dict[str, Any] | None = None,
        debug: bool = False
    ):
        """
        Creates a UnidimensionalModel object.

        Arguments:
            skill (str): The skill/concept this model is tracking.
            mastery_threshold (float):
                The value theta should reach to stop asking questions from this skill/concept.
            item_pool (ItemPool): All unanswered TestItem objects relating to this skill/concept.
            initial_theta (float): The initial ability value estimate, defaults to 0.0
            ability_estimator (Type[IEstimator]):
                The estimator class used to estimate theta, defaults to BayesModal
            estimator_args (dict[str, Any] | None):
                Arguments to provide to the estimator class, defaults to None
            item_selector (ItemSelectionStrategy):
                The selection strategy class used to select the next item, defaults to
                maximum_information_criterion
            item_selector_args (dict[str, Any] | None):
                Arguments to provide to the item selector class, defaults to None
            debug (bool):
                Whether to run the TestAssembler class in debug mode. Defaults to false
        """
        self.skill = skill
        self.mastery_threshold = mastery_threshold

        # default args if not provided
        if estimator_args is None:
            estimator_args = {
                "prior": NormalPrior(0, 1),
                "optimization_interval": (-4, 4)
            }
        if item_selector_args is None:
            item_selector_args = {}

        # Each skill has its own TestAssembler instance
        self.adaptive_test = TestAssembler(
            item_pool=item_pool,
            simulation_id=f"{skill}_sim",
            participant_id="student",
            ability_estimator=ability_estimator,
            estimator_args=estimator_args,
            item_selector=item_selector,
            item_selector_args=item_selector_args,
            initial_ability_level=initial_theta,
            simulation=False,
            debug=debug,
        )

    def get_theta(self) -> float:
        """Return the current ability estimate (theta)."""
        return self.adaptive_test.ability_level

    def set_theta(self, theta: float) -> None:
        """Set the current ability estimate (theta)."""
        self.adaptive_test.ability_level = theta

    def get_next_item(self) -> TestItem | None:
        """
        Ask the underlying TestAssembler to select the next best item.
        """
        try:
            return self.adaptive_test.get_next_item()
        except ItemSelectionException:
            # no items left in the item pool
            self.questions_left = False
            return None

    def load_history(self, history: list[tuple[int, TestItem]]) -> None:
        """
        Estimate theta from responses the student has already given, without
        touching the item pool.

        Unlike record_response, the items need not be in this model's pool: the
        history is evidence about the student, while the pool holds only the items
        still available to ask. Theta is estimated once over the whole history,
        starting from the model's prior. With an empty history, theta is unchanged.

        Arguments:
            history: (response, item) pairs, response being 1 if correct and 0 if not.
        """
        if not history:
            return
        for response, item in history:
            self.adaptive_test.response_pattern.append(response)
            self.adaptive_test.answered_items.append(item)

        est, se = self.adaptive_test.estimate_ability_level()
        self.adaptive_test.ability_level = est
        self.adaptive_test.standard_error = se
        self.mastery_reached = self.get_theta() > self.mastery_threshold

    def record_response(self, response: int, item: TestItem) -> None:
        """
        Record a response and update ability estimate.
        """
        # store response + item
        self.adaptive_test.response_pattern.append(response)
        self.adaptive_test.answered_items.append(item)
        self.adaptive_test.item_pool.delete_item(item)

        # update theta using TestAssembler's estimation method
        est, se = self.adaptive_test.estimate_ability_level()
        self.adaptive_test.ability_level = est
        self.adaptive_test.standard_error = se

        # if the student has reached the mastery threshold, stop asking questions from this skill

        if self.get_theta() > self.mastery_threshold:
            self.mastery_reached = True
