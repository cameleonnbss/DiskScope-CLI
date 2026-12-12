"""Report clarity: one schema per format, scan summary, unreadable folders,
Excel-safe CSV, and no hidden data in txt / json / html / csv.
"""
from __future__ import annotations

import csv
import io
import json
import time

import i18n
import i18n_extra
import reports
import ui


def _cache(with_errors: bool = True) -> dict:
    now = time.time()
    meta = {"finished": now, "duration": 42.0, "files": 12_345,
            "bytes": 987_654_321, "files_per_second": 294,
            "errors": 2, "access_denied": 1,
            "error_samples": [
                {"path": "C:\\System Volume Information",
                 "error": "PermissionError: [WinError 5] Access is denied"},
                {"path": "C:\\<b>weird</b>",
                 "error": "OSError: [WinError 33] lock violation"},
            ]}
    if not with_errors:
        meta.update(errors=0, access_denied=0, error_samples=[])
    return {
        "meta": meta,
        "trees": {"C:": {"name": "C:", "path": "C:\\", "size": 999,
                         "children": [{"name": "Users", "path": "C:\\Users",
                                       "size": 700, "children": []}]}},
        "bigfiles": [{"path": "C:\\x\\big.iso", "size": 5 * 1024 ** 3,
                      "mtime": now - 400 * 86400, "ext": ".iso", "drive": "C:"},
                     {"path": "C:\\x\\movie.mkv", "size": 2 * 1024 ** 3,
                      "mtime": now - 30 * 86400, "ext": ".mkv", "drive": "C:"}],
        "oldfiles": [],
        "apps": [{"name": "VLC"}],
        "games": {"launchers": {"Steam": [{"name": "Portal", "size": 1000},
                                          {"name": "HL2", "size": 500}]}},
    }


def _drives() -> list[dict]:
    total = 500 * 1024 ** 3
    free = 100 * 1024 ** 3
    used = 400 * 1024 ** 3
    return [{"mount": "C:\\", "label": "SYS", "total": total, "free": free,
             "used": used, "pct": used / total, "fstype": "NTFS",
             "kind": "SSD/HDD (fixe)"}]


def _report(with_errors: bool = True) -> dict:
    cleanup = {"safe": [{"path": "C:\\temp\\a.tmp", "size": 10, "reason": "temp"}],
               "review": [{"path": "C:\\old\\b.iso", "size": 20, "reason": "old"}],
               "safe_total": 10, "review_total": 20,
               "danger_notes": [], "advisories": []}
    return reports.build_report(_cache(with_errors), _drives(), cleanup)


def test_extra_catalog_covers_every_language():
    en_keys = set(i18n_extra.EXTRA_CATALOG["en"])
    for code, _name in i18n.LANGS:
        assert set(i18n_extra.EXTRA_CATALOG[code]) == en_keys, code


def test_extra_catalog_keys_resolve_in_every_language():
    prev = i18n.get_lang()
    try:
        for code, _name in i18n.LANGS:
            i18n.set_lang(code)
            for key in i18n_extra.EXTRA_CATALOG[code]:
                assert i18n.t(key) != key, f"{code} does not resolve {key}"
        i18n.set_lang("en")
        assert i18n.t("rep_unreadable") == "UNREADABLE FOLDERS"
        i18n.set_lang("fr")
        assert i18n.t("rep_unreadable") == "DOSSIERS ILLISIBLES"
    finally:
        i18n.set_lang(prev)


def test_report_has_scan_summary():
    r = _report()
    assert r["schema"] == reports.REPORT_SCHEMA
    assert r["app_version"] == ui.APP_VERSION
    scan = r["scan"]
    assert scan["files"] == 12_345
    assert scan["bytes"] == 987_654_321
    assert scan["errors"] == 2
    assert scan["access_denied"] == 1
    assert len(scan["error_samples"]) == 2


def test_insight_mentions_access_denied():
    r = _report()
    texts = " | ".join(txt for _lvl, txt in reports.build_insights(r))
    assert "access denied" in texts.lower()


def test_text_report_lists_unreadable_folders():
    txt = reports.render_text(_report())
    assert "UNREADABLE FOLDERS" in txt
    assert "System Volume Information" in txt
    assert "Access is denied" in txt
    assert "1 access denied" in txt


def test_text_report_scan_lines_absent_when_clean():
    txt = reports.render_text(_report(with_errors=False))
    assert "UNREADABLE FOLDERS" not in txt


def test_html_report_lists_and_escapes_errors():
    out = reports.render_html(_report())
    assert "Unreadable Folders" in out
    assert "System Volume Information" in out
    assert "<b>weird</b>" not in out       # escaped, never raw HTML
    assert "&lt;b&gt;weird&lt;/b&gt;" in out


def test_json_has_scan_block_and_schema():
    parsed = json.loads(reports.render_json(_report()))
    assert parsed["schema"] == 2
    assert parsed["scan"]["files_per_second"] == 294
    assert parsed["game_counts"]["Steam"] == 2


def test_csv_has_one_stable_schema():
    text = reports.render_csv(_report())
    rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    assert rows[0] == reports.CSV_COLUMNS
    assert all(len(row) == len(reports.CSV_COLUMNS) for row in rows), \
        "every CSV row must follow the same schema"
    sections = {row[0] for row in rows[1:]}
    assert {"meta", "drive", "top_user", "bigfile", "game",
            "cleanup_safe", "cleanup_review", "unreadable", "insight"} <= sections


def test_csv_rows_carry_real_numbers():
    rows = list(csv.reader(io.StringIO(reports.render_csv(_report())),
                           delimiter=";"))
    header = rows[0]
    idx = {name: header.index(name) for name in header}
    drive = next(r for r in rows if r[0] == "drive")
    assert drive[idx["path"]] == "C:\\"
    assert int(drive[idx["size_bytes"]]) == 500 * 1024 ** 3
    assert int(drive[idx["used_bytes"]]) == 400 * 1024 ** 3
    assert int(drive[idx["free_bytes"]]) == 100 * 1024 ** 3
    assert drive[idx["kind"]] == "NTFS"
    assert drive[idx["count"]] == "80"       # usage percent

    bad = next(r for r in rows if r[0] == "unreadable")
    assert "Access is denied" in bad[idx["detail"]]

    game = next(r for r in rows if r[0] == "game")
    assert game[idx["name"]] == "Steam"
    assert int(game[idx["size_bytes"]]) == 1500
    assert game[idx["count"]] == "2"


def test_csv_uses_scan_used_field_not_total_minus_free():
    cache = _cache()
    drives = _drives()
    drives[0]["used"] = 111          # deliberately different from total-free
    r = reports.build_report(cache, drives)
    rows = list(csv.reader(io.StringIO(reports.render_csv(r)), delimiter=";"))
    idx = rows[0].index("used_bytes")
    drive = next(row for row in rows if row[0] == "drive")
    assert drive[idx] == "111"


def test_all_exports_contain_the_unreadable_folder(tmp_path):
    r = _report()
    for fmt in ("txt", "json", "html", "csv"):
        path = reports.export(r, fmt, outdir=str(tmp_path))
        with open(path, encoding="utf-8-sig" if fmt == "csv" else "utf-8") as f:
            assert "System Volume Information" in f.read(), fmt


def test_csv_export_writes_bom_for_excel(tmp_path):
    path = reports.export(_report(), "csv", outdir=str(tmp_path))
    with open(path, "rb") as f:
        assert f.read(3) == b"\xef\xbb\xbf"


def test_csv_is_localized_free_but_accents_survive_export(tmp_path):
    prev = i18n.get_lang()
    try:
        i18n.set_lang("fr")
        r = _report()
        r["top_space_users"] = [{"name": "Téléchargements",
                                 "path": "C:\\Users\\caméléon\\Téléchargements",
                                 "size": 1}]
        path = reports.export(r, "csv", outdir=str(tmp_path))
        with open(path, encoding="utf-8-sig") as f:
            assert "caméléon" in f.read()
    finally:
        i18n.set_lang(prev)
