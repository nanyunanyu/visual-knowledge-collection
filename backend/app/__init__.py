"""Workbench package. Importing a worker or migration does not initialize the API."""


def __getattr__(name):
    if name == "app":
        from .api.server import app
        return app
    raise AttributeError(name)
