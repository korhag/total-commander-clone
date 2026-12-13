"""Consistent human-readable sizes for the Waypane interface."""


def formatFileSize(size_bytes):
    if size_bytes < 0:
        return ''
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if size_bytes < 1024:
            return f'{size_bytes} B' if unit == 'B' else f'{size_bytes:.1f} {unit}'
        size_bytes /= 1024.0
    return f'{size_bytes:.1f} PB'
