"""Importing this package registers every check and action."""
from core.system_check.checks import core, network, video, audio, obs, devices, system, actions  # noqa: F401
