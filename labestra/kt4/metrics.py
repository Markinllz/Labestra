"""Retrieval and telemetry evaluation. Owner: Oleg. Implementation pending."""

from collections.abc import Mapping


def retrieval_metrics(qrels: Mapping[str, Mapping[str, int]],
                      rankings: Mapping[str, Mapping[str, float]]) -> dict[str, float]:
    # Use ir_measures; retain all eligible queries, including empty rankings.
    raise NotImplementedError('KT4 ir_measures evaluation is not connected yet')
