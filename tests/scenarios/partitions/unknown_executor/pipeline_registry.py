"""Two nodes linked by an in-memory dataset, with no partitions."""

from kedro.pipeline import Pipeline, node


def clean(companies):
    return companies.dropna()


def summarize(cleaned):
    return cleaned.describe()


def register_pipelines():
    pipeline = Pipeline([
        node(clean, "companies", "cleaned", name="clean"),
        node(summarize, "cleaned", "report", name="summarize"),
    ])
    return {"__default__": pipeline}
