"""A node that runs per key and writes a report that belongs to its run."""

import pandas as pd
from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    frames = {key: load() for key, load in raw_sales.items()}
    report = pd.DataFrame({
        "key": list(frames),
        "missing": [int(frame.isna().sum().sum()) for frame in frames.values()],
    })
    return {key: frame.dropna() for key, frame in frames.items()}, report


def register_pipelines():
    pipeline = Pipeline([node(clean, "raw_sales", ["clean_sales", "quality_report"], name="clean")])
    return {"__default__": pipeline}
