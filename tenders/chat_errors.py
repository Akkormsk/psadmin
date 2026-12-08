"""Errors of shared engine selection and chat dispatch, not either agent runtime."""


class ChatEngineError(Exception):
    """Selection or invocation could not proceed; do not replay automatically."""
