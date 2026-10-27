"""
Book library built into MouseSearch: a sortable list of the ebook library with
Send to Kindle, plus the services e-readers talk to (KOSync, OPDS, Kobo store
sync) at the same URLs BookLore used.
"""

from .kobo import create_kobo_blueprint
from .kosync import create_kosync_blueprint
from .opds import create_opds_blueprint
from .service import LibraryService
from .web import create_web_blueprint

__all__ = [
    "LibraryService",
    "create_kobo_blueprint",
    "create_kosync_blueprint",
    "create_opds_blueprint",
    "create_web_blueprint",
]
