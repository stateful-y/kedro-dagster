"""One node that writes the partition of the run's key to two datasets."""

from kedro.pipeline import Pipeline, node


def split(raw_sales):
    large, small = {}, {}
    for key, load in raw_sales.items():
        frame = load()
        large[key] = frame[frame["amount"] >= 2]
        small[key] = frame[frame["amount"] < 2]
    return large, small


def register_pipelines():
    pipeline = Pipeline([node(split, "raw_sales", ["large_sales", "small_sales"], name="split")])
    return {"__default__": pipeline}
