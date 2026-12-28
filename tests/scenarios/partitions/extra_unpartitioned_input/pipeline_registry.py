"""One node that reads the partition of the run's key and a whole dataset."""

from kedro.pipeline import Pipeline, node


def convert(raw_sales, exchange_rates):
    rate = exchange_rates["rate"].iloc[0]
    return {key: load().assign(amount=lambda frame: frame["amount"] * rate) for key, load in raw_sales.items()}


def register_pipelines():
    pipeline = Pipeline([node(convert, ["raw_sales", "exchange_rates"], "converted_sales", name="convert")])
    return {"__default__": pipeline}
