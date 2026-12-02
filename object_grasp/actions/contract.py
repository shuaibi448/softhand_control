"""Validation error returned by the physical template planner."""

class ActionError(ValueError):
    def __init__(self, message, failure_class="llm_invalid_output"):
        super().__init__(message)
        self.failure_class = failure_class
