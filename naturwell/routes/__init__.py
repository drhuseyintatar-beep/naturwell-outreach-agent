"""HTTP route modules.

Each module defines ``router``; ``naturwell.api`` includes them in order.
Route code reads application state (``repo``, ``settings``, ``mailer``...) as
``_api.<name>`` so that ``naturwell.api.set_repository`` and test overrides of
those module attributes take effect at request time.
"""
