"""Helpers that observe how a dataset uses its storage."""


class CountingFilesystem:
    """Count the calls a dataset makes to its filesystem, and forbid listings."""

    LISTING = ("find", "ls", "glob", "walk", "listdir")

    def __init__(self, dataset, monkeypatch):
        self.calls: list[str] = []
        filesystem = dataset._filesystem
        exists = filesystem.exists

        def counted_exists(path, **kwargs):
            self.calls.append("exists")
            return exists(path, **kwargs)

        monkeypatch.setattr(filesystem, "exists", counted_exists)
        for name in self.LISTING:

            def listing(*args, _name=name, **kwargs):
                self.calls.append(_name)
                raise AssertionError(f"the storage location was listed with {_name}")

            monkeypatch.setattr(filesystem, name, listing)
