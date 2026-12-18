"""Commit staged files without discarding a changed destination."""
import os
from contextlib import ExitStack
from typing import NamedTuple

from windows_file_safety import LockedFile, open_stream, stream_names, unique_backup


class DestinationChanged(OSError):
    pass


class VerificationFailed(OSError):
    """The published output demonstrably differs from the staged copy."""


def set_aside_unverified(destination, staged_stat):
    """Keep an altered file for recovery without moving another app's file."""
    if os.name != 'nt' or not staged_stat.st_ino or not os.path.lexists(destination):
        return None
    with LockedFile(destination, delete=True, read=False) as output:
        if not os.path.samestat(staged_stat, os.lstat(destination)):
            return None
        recovery = unique_backup(destination)
        output.rename(recovery)
        return recovery


class DestinationSnapshot(NamedTuple):
    identity: object
    change: object


class RecoveryRequired(OSError):
    def __init__(self, backup, message):
        self.backup = backup
        super().__init__(f'{message} The previous destination is at: {backup}')


def replace_with_backup(temporary, destination, expected, signature, commit_new, *, verify=None):
    """Lock and rename the exact reviewed file, then publish without overwrite.

    Verification runs while the original is still locked and recoverable.
    Return the backup path if it could not be removed. If rollback cannot be
    completed, raise RecoveryRequired and leave the backup untouched.
    """
    if os.name != 'nt':
        raise OSError('Safe replacement is unavailable on this filesystem. The existing file was kept.')
    with ExitStack() as stack:
        locked = stack.enter_context(LockedFile(destination, delete=True, read=False))
        for suffix in stream_names(destination):
            stack.enter_context(open_stream(destination + suffix))
        if expected is None or signature(destination) != expected:
            raise DestinationChanged('Destination changed after review.')
        backup = unique_backup(destination)
        locked.rename(backup)
        try:
            moved = signature(backup)
            if moved is None or moved.identity != expected.identity:
                raise DestinationChanged('Destination changed while the replacement was prepared.')
            if not commit_new(temporary, destination):
                raise DestinationChanged('Another item appeared at the destination.')
            if verify:
                verify()
        except BaseException as error:
            try:
                locked.rename(destination)
            except (OSError, ValueError, NotImplementedError) as rollback:
                raise RecoveryRequired(backup, f'{error} Could not restore the previous destination: {rollback}') from error
            raise
        try:
            if signature(backup) != moved:
                return backup
            locked.delete(validate=lambda: signature(backup) == moved)
        except (OSError, ValueError, NotImplementedError):
            return backup
    return None
