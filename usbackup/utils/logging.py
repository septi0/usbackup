import logging

class NoExceptionFormatter(logging.Formatter):
    def format(self, record):
        exc_info = record.exc_info
        record.exc_info = None
        
        formatted = super().format(record)
        
        record.exc_info = exc_info
        
        return formatted

class OperationalErrorFormatter(NoExceptionFormatter):
    """
    Logs the given exceptions (failures of the tools and hosts usbackup works with) in one line, any other one with its traceback.
    """
    def __init__(self, fmt: str, *, one_line: tuple[type[BaseException], ...]) -> None:
        super().__init__(fmt)
        self._one_line: tuple[type[BaseException], ...] = one_line

    def format(self, record):
        if record.exc_info and record.exc_info[0] and issubclass(record.exc_info[0], self._one_line):
            return super().format(record)

        return logging.Formatter.format(self, record)
