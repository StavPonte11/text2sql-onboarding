"""What the user is told when an agent run raised instead of finishing (both agents)."""


def run_failure(exc: Exception) -> str:
    """The reason shown to the user when a run raised (the model server failed, a service was down, ...)."""
    return f"שגיאה בהרצת הסוכן ({type(exc).__name__}: {str(exc)[:200]})"
