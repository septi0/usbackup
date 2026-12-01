from abc import ABC, abstractmethod

__all__ = ['StreamTransform', 'StreamTransformError']

class StreamTransformError(Exception):
    pass

class StreamTransform(ABC):
    """
    A lossless change of a stream, applied on backup and undone on restore, e.g. to make dumps deduplicate better.
    """
    def __init__(self, *, reverse: bool = False) -> None:
        # reverse undoes the change, restoring the original stream
        self._reverse: bool = reverse

    @abstractmethod
    def feed(self, data: bytes) -> bytes:
        """
        The changed bytes for the next part of the stream, raises StreamTransformError on data it doesn't expect.
        """

    @abstractmethod
    def finish(self) -> None:
        """
        Raises StreamTransformError if the stream ended where it can't end.
        """
