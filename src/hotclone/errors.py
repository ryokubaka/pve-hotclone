"""Error types and exit codes for the hotclone CLI."""


class HotcloneError(Exception):
    """Base error for hotclone."""

    exit_code = 1


class ValidationError(HotcloneError):
    """The plan or caller input is invalid."""

    exit_code = 2


class HostError(HotcloneError):
    """The Proxmox host is not usable for this operation."""

    exit_code = 3


class CloneError(HotcloneError):
    """The clone failed. Sources were resumed and partial targets removed."""

    exit_code = 4


class CleanupError(HotcloneError):
    """Cleanup failed."""

    exit_code = 5
