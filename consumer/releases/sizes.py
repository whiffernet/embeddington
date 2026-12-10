"""Byte counts in the words the install wizard uses.

Standard library only: the launcher's install plan imports it before the clone has any of
its packages installed.
"""


def human_size(n: int) -> str:
    """Show a byte count the way the install wizard does, in decimal units.

    Below a gigabyte the size is whole megabytes ("628 MB"); from a gigabyte up it is
    gigabytes with one decimal place ("1.7 GB"). Both round half up, and a size that rounds to
    1000 MB is shown as "1.0 GB". A non-empty size is never shown as "0 MB".

    Args:
        n: A size in bytes.

    Returns:
        The size, for example "628 MB" or "1.7 GB".

    Raises:
        ValueError: ``n`` is not a non-negative integer.
    """
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ValueError(f"size {n!r} is not a non-negative number of bytes")
    megabytes = (n + 500_000) // 1_000_000
    if megabytes < 1000:
        return f"{max(megabytes, 1) if n else 0} MB"
    tenths = (n + 50_000_000) // 100_000_000
    return f"{tenths // 10}.{tenths % 10} GB"
