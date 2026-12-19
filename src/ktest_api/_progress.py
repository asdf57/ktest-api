"""The "still waiting" lines of a long wait."""

PROGRESS_EVERY = 60.0  # seconds between the "still waiting" lines of a wait


def progress_line(what: str, elapsed: float, timeout: float, status: object = None) -> str:
    line = f"still waiting: {what} ({elapsed:.0f}s of {timeout:.0f}s)"
    return f"{line}: {status}" if status is not None else line
