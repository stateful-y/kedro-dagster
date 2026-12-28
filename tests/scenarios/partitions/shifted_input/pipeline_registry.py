"""One node that reads the partition of the previous day from one of its inputs."""

from kedro.pipeline import Pipeline, node


def compute_revenue(sales, prices):
    # `prices` holds the previous day, or nothing for the first day of the definition.
    price = next(iter(prices.values()))()["amount"].iloc[0] if prices else 1.0
    return {key: load().assign(revenue=lambda frame: frame["amount"] * price) for key, load in sales.items()}


def register_pipelines():
    pipeline = Pipeline([node(compute_revenue, ["sales", "prices"], "revenue", name="compute_revenue")])
    return {"__default__": pipeline}
