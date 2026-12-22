"""Handle one scraped email. Not written yet.

main.py calls ``process(message)`` once per message, oldest first. ``message`` is a
full-format Gmail message resource (see sync.py). Any exception raised here is
logged by main.py in the ``process_errors`` table; the rest of the batch continues.
"""


def process(message: dict) -> None:
    """Process a single Gmail message. TODO: implement."""
