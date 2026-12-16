"""Zotero SQLite deduplication, collection reading, and Zotero RDF export."""

from ref_downloader.zotero.dedup import (
    apply_zotero_dedup,
    index_zotero_pdfs,
    read_zotero_collection_items,
)
from ref_downloader.zotero.rdf_export import export_zotero_rdf

__all__ = [
    "apply_zotero_dedup",
    "export_zotero_rdf",
    "index_zotero_pdfs",
    "read_zotero_collection_items",
]
