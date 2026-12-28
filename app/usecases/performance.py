from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from typing import TypedDict

import akatsuki_pp_py
import rosu_pp_py

from app.constants.mods import Mods


@dataclass
class ScoreParams:
    mode: int
    mods: int | None = None
    combo: int | None = None

    # caller may pass either acc OR 300/100/50/geki/katu/miss
    # passing both will result in a value error being raised
    acc: float | None = None

    n300: int | None = None
    n100: int | None = None
    n50: int | None = None
    ngeki: int | None = None
    nkatu: int | None = None
    nmiss: int | None = None

    # osu!stable's total score; improves miss estimation for osu!standard
    legacy_total_score: int | None = None


class PerformanceRating(TypedDict):
    pp: float
    pp_acc: float | None
    pp_aim: float | None
    pp_speed: float | None
    pp_flashlight: float | None
    pp_reading: float | None
    effective_miss_count: float | None
    pp_difficulty: float | None


class DifficultyRating(TypedDict):
    stars: float
    aim: float | None
    speed: float | None
    flashlight: float | None
    slider_factor: float | None
    speed_note_count: float | None
    stamina: float | None
    color: float | None
    rhythm: float | None
    peak: float | None
    reading: float | None


class PerformanceResult(TypedDict):
    performance: PerformanceRating
    difficulty: DifficultyRating


ROSU_GAME_MODES = {
    0: rosu_pp_py.GameMode.Osu,
    1: rosu_pp_py.GameMode.Taiko,
    2: rosu_pp_py.GameMode.Catch,
    3: rosu_pp_py.GameMode.Mania,
}


def _calculate_akatsuki(osu_file_path: str, score: ScoreParams, mods: int) -> Any:
    """Calculate performance using akatsuki's relax & autopilot formulas."""
    calculator = akatsuki_pp_py.Calculator(
        mode=score.mode,
        mods=mods,
        combo=score.combo,
        acc=score.acc,
        n300=score.n300,
        n100=score.n100,
        n50=score.n50,
        n_geki=score.ngeki,
        n_katu=score.nkatu,
        n_misses=score.nmiss,
    )
    return calculator.performance(akatsuki_pp_py.Beatmap(path=osu_file_path))


def _calculate_rosu(osu_file_path: str, score: ScoreParams, mods: int) -> Any | None:
    """Calculate performance using the official formulas.

    Returns None for maps which are unsafe to calculate.
    """
    # NOTE: conversion mutates the beatmap & depends on mods,
    # so the beatmap must not be shared between scores.
    beatmap = rosu_pp_py.Beatmap(path=osu_file_path)
    if beatmap.is_suspicious():
        return None

    game_mode = ROSU_GAME_MODES[score.mode]
    if beatmap.mode != game_mode:
        beatmap.convert(game_mode, mods)

    params = {
        "combo": score.combo,
        "accuracy": score.acc,
        "n300": score.n300,
        "n100": score.n100,
        "n50": score.n50,
        "n_geki": score.ngeki,
        "n_katu": score.nkatu,
        "misses": score.nmiss,
    }
    if score.mode == 0:
        params["legacy_total_score"] = score.legacy_total_score

    # rosu-pp does not accept None for unspecified values
    calculator = rosu_pp_py.Performance(
        mods=mods,
        lazer=False,
        **{key: value for key, value in params.items() if value is not None},
    )
    return calculator.calculate(beatmap)


def calculate_performances(
    osu_file_path: str,
    scores: Iterable[ScoreParams],
) -> list[PerformanceResult]:
    """\
    Calculate performance for multiple scores on a single beatmap.

    Relax & autopilot scores use akatsuki-pp; everything else uses rosu-pp.

    TODO: Some level of error handling & returning to caller should be
    implemented here to handle cases where e.g. the beatmap file is invalid
    or there an issue during calculation.
    """
    results: list[PerformanceResult] = []

    for score in scores:
        if score.acc and (
            score.n300 or score.n100 or score.n50 or score.ngeki or score.nkatu
        ):
            raise ValueError(
                "Must not specify accuracy AND 300/100/50/geki/katu. Only one or the other.",
            )

        mods = int(score.mods or 0)

        # the pp libraries ignore NC and require DT
        if mods & Mods.NIGHTCORE:
            mods |= int(Mods.DOUBLETIME)

        if mods & (Mods.RELAX | Mods.AUTOPILOT):
            result = _calculate_akatsuki(osu_file_path, score, mods)
        else:
            result = _calculate_rosu(osu_file_path, score, mods)

        # the libraries expose slightly different sets of attributes
        difficulty = getattr(result, "difficulty", None)

        pp = getattr(result, "pp", 0.0)
        if math.isnan(pp) or math.isinf(pp):
            # TODO: report to logserver
            pp = 0.0
        else:
            pp = round(pp, 3)

        results.append(
            {
                "performance": {
                    "pp": pp,
                    "pp_acc": getattr(
                        result,
                        "pp_accuracy",
                        getattr(result, "pp_acc", None),
                    ),
                    "pp_aim": getattr(result, "pp_aim", None),
                    "pp_speed": getattr(result, "pp_speed", None),
                    "pp_flashlight": getattr(result, "pp_flashlight", None),
                    "pp_reading": getattr(result, "pp_reading", None),
                    "effective_miss_count": getattr(
                        result,
                        "effective_miss_count",
                        None,
                    ),
                    "pp_difficulty": getattr(result, "pp_difficulty", None),
                },
                "difficulty": {
                    "stars": getattr(difficulty, "stars", 0.0),
                    "aim": getattr(difficulty, "aim", None),
                    "speed": getattr(difficulty, "speed", None),
                    "flashlight": getattr(difficulty, "flashlight", None),
                    "slider_factor": getattr(difficulty, "slider_factor", None),
                    "speed_note_count": getattr(difficulty, "speed_note_count", None),
                    "stamina": getattr(difficulty, "stamina", None),
                    "color": getattr(difficulty, "color", None),
                    "rhythm": getattr(difficulty, "rhythm", None),
                    "peak": getattr(difficulty, "peak", None),
                    "reading": getattr(difficulty, "reading", None),
                },
            },
        )

    return results
