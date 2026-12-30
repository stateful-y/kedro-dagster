"""One node that reads the partition of the run's key from two datasets."""

from kedro.pipeline import Pipeline, node


def compute_revenue(sales, prices):
    return {key: load().assign(price=prices[key]()["amount"]) for key, load in sales.items()}


def register_pipelines():
    pipeline = Pipeline([node(compute_revenue, ["sales", "prices"], "revenue", name="compute_revenue")])
    return {"__default__": pipeline}
