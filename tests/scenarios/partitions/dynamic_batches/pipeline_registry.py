"""A writer of all keys registers the keys of a dynamic definition, then a keyed job reads one of them."""

from kedro.pipeline import Pipeline, node


def split_batches(batch_archive):
    return {batch: frame.drop(columns="batch") for batch, frame in batch_archive.groupby("batch")}


def clean(raw_batches):
    return {key: load().dropna() for key, load in raw_batches.items()}


def register_pipelines():
    split = Pipeline([node(split_batches, "batch_archive", "raw_batches", name="split_batches")])
    clean_pipeline = Pipeline([node(clean, "raw_batches", "clean_batches", name="clean")])
    return {"__default__": split + clean_pipeline, "split": split, "clean": clean_pipeline}
