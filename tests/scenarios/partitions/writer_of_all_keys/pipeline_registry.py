"""One node that runs with no key and writes every partition it finds in an archive."""

from kedro.pipeline import Pipeline, node


def split_archive(archive):
    return {key: frame.drop(columns="key") for key, frame in archive.groupby("key")}


def register_pipelines():
    pipeline = Pipeline([node(split_archive, "archive", "raw_sales", name="split_archive")])
    return {"__default__": pipeline}
