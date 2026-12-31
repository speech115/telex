"""The models of tools/tear without the `tear` command: a short random walk, so that they do not fall behind the code."""

import asyncio
import random
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parents[1] / "tools" / "tear"))

from host import OpenCtx, TearAssertionError
from run import SPECS


async def walk(spec, seed: int, bug: str | None, steps: int) -> None:
    dice, trial = random.Random(seed), spec.factory()

    async def done(result):
        return await result if hasattr(result, "__await__") else result

    await done(trial.open(OpenCtx(seed=seed, now_ns=0, node=spec.hosts[0], data_dir="", bug=bug, restart=False)))
    try:
        for _ in range(steps):
            offered = trial.choices()
            [chosen] = dice.choices(offered, [c.get("weight", 1) for c in offered])
            await done(trial.act(chosen["action"]))
            await done(trial.check())
    finally:
        await done(trial.close())


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.id)
def test_a_model_holds_and_finds_its_planted_bug(spec):
    for seed in range(5):
        asyncio.run(walk(spec, seed, None, spec.max_steps))
    with pytest.raises(TearAssertionError):
        for seed in range(60):
            asyncio.run(walk(spec, seed, spec.bug, spec.max_steps))
