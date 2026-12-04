import math
import random
from typing import List


class EXP3Bandit:
    """
    Adversarial Multi-Armed Bandit (EXP3) for online adaptation to rival pricing regimes.
    Each arm represents a rival-price assumption / aggressiveness offset relative to
    half the reservation price (or observed zone average).
    """

    def __init__(self, arms: List[float] | None = None, gamma: float = 0.15, seed: int = 42):
        self.arms = arms if arms is not None else [-0.15, -0.07, 0.0, 0.07, 0.15]
        self.gamma = gamma
        self.weights = [1.0 for _ in self.arms]
        self.last_arm_idx: int | None = None
        self.last_prob: float = 1.0
        self.rng = random.Random(seed)

    def probabilities(self) -> List[float]:
        k = len(self.arms)
        total_w = sum(self.weights)
        if total_w <= 0:
            return [1.0 / k] * k
        return [
            (1.0 - self.gamma) * (w / total_w) + (self.gamma / k)
            for w in self.weights
        ]

    def select_arm(self) -> tuple[int, float]:
        probs = self.probabilities()
        r = self.rng.random()
        cum = 0.0
        chosen = len(probs) - 1
        for i, p in enumerate(probs):
            cum += p
            if r <= cum:
                chosen = i
                break
        self.last_arm_idx = chosen
        self.last_prob = max(1e-6, probs[chosen])
        return chosen, self.arms[chosen]

    def best_arm_offset(self) -> float:
        best_i = max(range(len(self.weights)), key=lambda i: self.weights[i])
        return self.arms[best_i]

    def update(self, reward_norm: float):
        """
        Update the last selected arm with a bounded reward in [0.0, 1.0].
        """
        if self.last_arm_idx is None:
            return
        r_clipped = max(0.0, min(1.0, reward_norm))
        k = len(self.arms)
        est_reward = r_clipped / self.last_prob
        growth = math.exp((self.gamma * est_reward) / k)
        self.weights[self.last_arm_idx] *= min(growth, 50.0)

        # Renormalize to prevent floating-point overflow on long games.
        max_w = max(self.weights)
        if max_w > 1e6:
            self.weights = [w / max_w for w in self.weights]
