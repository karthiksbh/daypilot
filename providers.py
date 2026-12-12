"""The error every external provider (calendar, mail) raises."""


class ProviderError(Exception):
    """A provider call failed. The message is safe to show the model and the user."""
