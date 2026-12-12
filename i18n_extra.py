"""DiskTop - i18n_extra.py

Catalog supplement for the report / scan-error strings added in 2.6.0.

Why a separate module: the main catalogs in ``i18n.py`` stay untouched by
release tooling, and these few strings are only used by ``reports.py`` and
the scan warnings. Importing this module merges the entries into the live
catalogs, so ``i18n.t("rep_unreadable")`` works exactly like a key defined
in ``i18n.py`` - same fallback chain (active language -> English -> key).

Adding a language here is the same as adding one in ``i18n.py``: one dict
with the same keys.
"""
from __future__ import annotations

import i18n

EXTRA_CATALOG: dict[str, dict[str, str]] = {
    "en": {
        "rep_scan_info": "Scan: {files} files, {size}, {dur}, {errors} unreadable",
        "rep_unreadable": "UNREADABLE FOLDERS",
        "rep_access_denied": "{n} access denied",
        "ins_denied": "{n} folder(s) could not be read (access denied) - listed in the report.",
        "vw_scan_errors": "Scan warning: {n} unreadable item(s), {denied} access denied - see the report.",
    },
    "fr": {
        "rep_scan_info": "Scan : {files} fichiers, {size}, {dur}, {errors} illisibles",
        "rep_unreadable": "DOSSIERS ILLISIBLES",
        "rep_access_denied": "{n} accès refusé(s)",
        "ins_denied": "{n} dossier(s) illisible(s) (accès refusé) — listés dans le rapport.",
        "vw_scan_errors": "Attention : {n} élément(s) illisible(s), {denied} accès refusé(s) — voir le rapport.",
    },
    "es": {
        "rep_scan_info": "Escaneo: {files} archivos, {size}, {dur}, {errors} ilegibles",
        "rep_unreadable": "CARPETAS ILEGIBLES",
        "rep_access_denied": "{n} acceso denegado",
        "ins_denied": "{n} carpeta(s) ilegible(s) (acceso denegado) — listadas en el informe.",
        "vw_scan_errors": "Aviso: {n} elemento(s) ilegible(s), {denied} acceso denegado - ver el informe.",
    },
    "de": {
        "rep_scan_info": "Scan: {files} Dateien, {size}, {dur}, {errors} unlesbar",
        "rep_unreadable": "UNLESBARE ORDNER",
        "rep_access_denied": "{n} Zugriff verweigert",
        "ins_denied": "{n} Ordner konnten nicht gelesen werden (Zugriff verweigert) - im Bericht aufgeführt.",
        "vw_scan_errors": "Warnung: {n} unlesbare(s) Element(e), {denied} Zugriff verweigert - siehe Bericht.",
    },
    "it": {
        "rep_scan_info": "Scansione: {files} file, {size}, {dur}, {errors} illeggibili",
        "rep_unreadable": "CARTELLE ILLEGGIBILI",
        "rep_access_denied": "{n} accesso negato",
        "ins_denied": "{n} cartella/e non leggibili (accesso negato) - elencate nel report.",
        "vw_scan_errors": "Avviso: {n} elemento/i illeggibile/i, {denied} accesso negato - vedi il report.",
    },
}


def install() -> None:
    """Merge EXTRA_CATALOG into i18n._CATALOG (idempotent)."""
    for code, entries in EXTRA_CATALOG.items():
        i18n._CATALOG.setdefault(code, {}).update(entries)


install()
