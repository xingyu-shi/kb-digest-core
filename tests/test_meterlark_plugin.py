"""Unit tests for the Meterlark stdio-json dashboard & notification plugin."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "integrations" / "meterlark"
PLUGIN_MANIFEST = PLUGIN_DIR / "plugin.json"
PLUGIN_BIN = PLUGIN_DIR / "bin" / "kb-digest-meterlark"


def _load_plugin_module():
    loader = importlib.machinery.SourceFileLoader("kb_digest_meterlark_mod", str(PLUGIN_BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _write_config(state_dir: Path, **overrides) -> None:
    cfg = {
        "version": 2,
        "enabled": True,
        "write_scope": ["cairn", "personal"],
        "create_scope": None,
        "idle_seconds": 3600,
        "max_age_seconds": 18000,
    }
    cfg.update(overrides)
    (state_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")


def _init_state_db(
    state_dir: Path,
    *,
    sessions: list[dict] | None = None,
    receipts: list[dict] | None = None,
    publications: list[tuple[str, dict]] | None = None,
) -> None:
    db_path = state_dir / "state.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS sessions (key TEXT PRIMARY KEY, updated REAL, record TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS publications (key TEXT PRIMARY KEY, record TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS receipts (job TEXT PRIMARY KEY, session TEXT, origin TEXT, record TEXT NOT NULL)"
        )
        conn.execute("DELETE FROM sessions")
        conn.execute("DELETE FROM publications")
        conn.execute("DELETE FROM receipts")
        for s in sessions or []:
            conn.execute(
                "INSERT OR REPLACE INTO sessions VALUES (?, ?, ?)",
                (s["key"], float(s.get("updated") or time.time()), json.dumps(s)),
            )
        for r in receipts or []:
            conn.execute(
                "INSERT OR REPLACE INTO receipts VALUES (?, ?, ?, ?)",
                (r["job"], r.get("session", "s1"), r.get("origin", "auto"), json.dumps(r)),
            )
        for key, pub in publications or []:
            conn.execute("INSERT OR REPLACE INTO publications VALUES (?, ?)", (key, json.dumps(pub)))
        conn.commit()
    finally:
        conn.close()


def _append_audit_rows(state_dir: Path, rows: list[dict], month: str | None = None) -> None:
    audit_dir = state_dir / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    m = month or time.strftime("%Y-%m", time.gmtime())
    db_path = audit_dir / f".kb-audit-{m}.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kb_writes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at REAL NOT NULL,
                batch_id TEXT NOT NULL,
                trigger TEXT NOT NULL,
                article_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                action TEXT NOT NULL,
                title TEXT NOT NULL,
                folder TEXT NOT NULL
            )
            """
        )
        for row in rows:
            conn.execute(
                "INSERT INTO kb_writes (recorded_at, batch_id, trigger, article_id, revision, action, title, folder) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    float(row["recorded_at"]),
                    row["batch_id"],
                    row.get("trigger", "local_auto_digest"),
                    row["article_id"],
                    int(row.get("revision", 1)),
                    row.get("action", "updated"),
                    row.get("title", "Sample Article"),
                    row.get("folder", "cairn/guides"),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _make_fake_cli(path: Path, payload: dict, returncode: int = 0) -> None:
    script = (
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"sys.stdout.write(json.dumps({payload!r}))\n"
        f"raise SystemExit({returncode})\n"
    )
    path.write_text(script, encoding="utf-8")
    os.chmod(path, 0o755)


class TestMeterlarkPlugin(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_plugin_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "kb-digest"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.fake_plist = self.root / "none.plist"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _healthy_cli_payload(self, *, enabled: bool = True, due: int = 1, up_to_date: int = 10) -> dict:
        return {
            "enabled": enabled,
            "mode": "full",
            "due": due,
            "up_to_date": up_to_date,
            "backed_off": 0,
            "pending_publications": 0,
            "paused_sessions": [],
            "errored_sessions": [],
            "scheduler": {"platform": "darwin", "status": "ok", "installed": True, "loaded": True, "summary": "launchd ok"},
            "activity": {"today": {"created": 0, "updated": 0, "other": 0, "total": 0, "runs": 3, "articles": []}, "last_7d": {}},
        }

    def _assert_localized_text(self, val, path: str) -> None:
        if isinstance(val, str):
            self.assertTrue(len(val) > 0 and val == val.strip(), f"{path}: invalid string {val!r}")
            return
        self.assertIsInstance(val, dict, f"{path}: expected str or localized dict, got {type(val).__name__}")
        self.assertIn("fallback", val, f"{path}: missing fallback")
        self.assertNotIn("text", val, f"{path}: unexpected 'text' wrapper on PluginLocalizedText")
        fb = val["fallback"]
        self.assertIsInstance(fb, str, f"{path}.fallback: expected str")
        self.assertTrue(len(fb) > 0 and fb == fb.strip(), f"{path}.fallback: invalid string {fb!r}")
        if "translations" in val and val["translations"] is not None:
            tr = val["translations"]
            self.assertIsInstance(tr, dict, f"{path}.translations: expected dict")
            for k, v in tr.items():
                self.assertIsInstance(k, str, f"{path}.translations key: expected str")
                self.assertIsInstance(v, str, f"{path}.translations[{k!r}]: expected str")
                self.assertTrue(len(v) > 0 and v == v.strip(), f"{path}.translations[{k!r}]: invalid string {v!r}")

    def _assert_text_payload(self, val, path: str) -> None:
        self.assertIsInstance(val, dict, f"{path}: expected PluginTextPayload dict, got {type(val).__name__}")
        self.assertIn("text", val, f"{path}: missing 'text' key required by PluginTextPayload")
        self._assert_localized_text(val["text"], f"{path}.text")
        if "accessibilityText" in val and val["accessibilityText"] is not None:
            self._assert_localized_text(val["accessibilityText"], f"{path}.accessibilityText")

    def _assert_valid_dashboard_document(self, doc: dict) -> None:
        self.assertIsInstance(doc, dict)
        self.assertEqual(doc.get("protocolVersion"), 1)
        self.assertIsInstance(doc.get("pluginID"), str)
        self.assertTrue(doc["pluginID"])
        lifecycle = doc.get("lifecycle")
        self.assertIsInstance(lifecycle, dict)
        kind = lifecycle.get("kind")
        self.assertIn(kind, ("ready", "loading", "unavailable", "error", "stale"))
        if kind != "ready":
            self.assertIn("message", lifecycle)
            self._assert_text_payload(lifecycle["message"], "lifecycle.message")
        elif "message" in lifecycle and lifecycle["message"] is not None:
            self._assert_text_payload(lifecycle["message"], "lifecycle.message")

        blocks = doc.get("blocks")
        self.assertIsInstance(blocks, list)
        self.assertLessEqual(len(blocks), 16)
        block_ids = set()
        for bi, block in enumerate(blocks):
            bp = f"blocks[{bi}]"
            self.assertIsInstance(block, dict)
            bid = block.get("id")
            self.assertIsInstance(bid, str)
            self.assertNotIn(bid, block_ids, f"{bp}: duplicate block id {bid!r}")
            block_ids.add(bid)
            btype = block.get("type")
            if btype == "metricGrid":
                if "title" in block and block["title"] is not None:
                    self._assert_text_payload(block["title"], f"{bp}.title")
                self.assertIn(block.get("columns"), (1, 2, 3, 4))
                tiles = block.get("tiles")
                self.assertIsInstance(tiles, list)
                self.assertLessEqual(len(tiles), 16)
                tile_ids = set()
                for ti, tile in enumerate(tiles):
                    tp = f"{bp}.tiles[{ti}]"
                    tid = tile.get("id")
                    self.assertIsInstance(tid, str)
                    self.assertNotIn(tid, tile_ids, f"{tp}: duplicate tile id {tid!r}")
                    tile_ids.add(tid)
                    self._assert_text_payload(tile.get("header"), f"{tp}.header")
                    primary = tile.get("primary")
                    self.assertIsInstance(primary, dict, f"{tp}.primary: expected dict")
                    pkind = primary.get("kind")
                    self.assertIn(pkind, ("text", "integer", "decimal", "currency"))
                    if pkind == "text":
                        self.assertNotIn("value", primary, f"{tp}.primary: text kind must not contain value")
                    elif pkind == "integer":
                        self.assertIsInstance(primary.get("value"), int)
                        self.assertNotIsInstance(primary.get("value"), bool)
                    else:
                        self.assertIsInstance(primary.get("value"), (int, float))
                        self.assertNotIsInstance(primary.get("value"), bool)
                    self._assert_text_payload(primary.get("display"), f"{tp}.primary.display")
                    if "detail" in tile and tile["detail"] is not None:
                        self._assert_text_payload(tile["detail"], f"{tp}.detail")
            elif btype == "progressList":
                header = block.get("header")
                self.assertIsInstance(header, dict, f"{bp}.header: expected dict")
                self._assert_text_payload(header.get("title"), f"{bp}.header.title")
                if "subtitle" in header and header["subtitle"] is not None:
                    self._assert_text_payload(header["subtitle"], f"{bp}.header.subtitle")
                ts = header.get("trailingStatus")
                if ts is not None:
                    self.assertIsInstance(ts, dict, f"{bp}.header.trailingStatus: expected dict")
                    status = ts.get("status")
                    self.assertIsInstance(status, dict)
                    self.assertIn(status.get("kind"), ("normal", "alert", "disabled", "noData"))
                    self._assert_text_payload(status.get("text"), f"{bp}.header.trailingStatus.status.text")
                items = block.get("items")
                self.assertIsInstance(items, list)
                self.assertLessEqual(len(items), 64)
                item_ids = set()
                for ii, item in enumerate(items):
                    ip = f"{bp}.items[{ii}]"
                    iid = item.get("id")
                    self.assertIsInstance(iid, str)
                    self.assertNotIn(iid, item_ids, f"{ip}: duplicate item id {iid!r}")
                    item_ids.add(iid)
                    itype = item.get("type")
                    self.assertIn(itype, ("progress", "progressUnavailable", "value", "status"))
                    self._assert_text_payload(item.get("label"), f"{ip}.label")
                    if itype in ("progress", "value"):
                        self._assert_text_payload(item.get("value"), f"{ip}.value")
                    else:
                        self._assert_text_payload(item.get("message"), f"{ip}.message")
                    istatus = item.get("status")
                    self.assertIsInstance(istatus, dict)
                    self.assertIn(istatus.get("kind"), ("normal", "alert", "disabled", "noData"))
                    self._assert_text_payload(istatus.get("text"), f"{ip}.status.text")
            else:
                self.fail(f"{bp}: unknown block type {btype!r}")

        notifications = doc.get("notifications")
        if notifications is not None:
            self.assertIsInstance(notifications, list)
            self.assertLessEqual(len(notifications), 32)
            nids = set()
            for ni, n in enumerate(notifications):
                np = f"notifications[{ni}]"
                self.assertIsInstance(n, dict)
                nid = n.get("id")
                self.assertIsInstance(nid, str)
                self.assertTrue(0 < len(nid.encode("utf-8")) <= 128)
                self.assertNotIn(nid, nids, f"{np}: duplicate notification id {nid!r}")
                nids.add(nid)
                ntype = n.get("type")
                self.assertIsInstance(ntype, str)
                parts = ntype.split(".")
                self.assertGreaterEqual(len(parts), 2, f"{np}.type must contain at least one dot")
                self.assertTrue(all(parts), f"{np}.type must not have empty components")
                if "severity" in n and n["severity"] is not None:
                    self.assertIn(n["severity"], ("info", "success", "warning", "error"))
                if "category" in n and n["category"] is not None:
                    self._assert_localized_text(n["category"], f"{np}.category")
                self._assert_localized_text(n.get("title"), f"{np}.title")
                self._assert_localized_text(n.get("body"), f"{np}.body")
                if "createdAt" in n and n["createdAt"] is not None:
                    self.assertIsInstance(n["createdAt"], (int, float))
                    self.assertGreater(n["createdAt"], 0)

    def test_manifest_is_valid_stdio_json(self) -> None:
        manifest = json.loads(PLUGIN_MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(manifest["id"], "com.xingyu.kb-digest")
        self.assertEqual(manifest["transport"], "stdio-json")
        self.assertEqual(manifest["capabilities"], ["dashboard"])
        self.assertTrue((PLUGIN_DIR / manifest["entrypoint"]).is_file())
        self.assertTrue(os.access(PLUGIN_DIR / manifest["entrypoint"], os.X_OK))

    def test_missing_config_returns_unavailable(self) -> None:
        doc = self.mod.build_document(
            {"pluginID": "com.xingyu.kb-digest", "configuration": {"homeDir": str(self.state_dir)}},
            now=time.time(),
            plist_path=self.fake_plist,
        )
        self._assert_valid_dashboard_document(doc)
        self.assertEqual(doc["lifecycle"]["kind"], "unavailable")
        self.assertEqual(doc["blocks"], [])
        self.assertEqual(doc["notifications"], [])

    def test_healthy_dashboard_and_first_run_baseline_seeding(self) -> None:
        now = time.time()
        _write_config(self.state_dir)
        _init_state_db(self.state_dir, receipts=[{"job": "j1", "status": "applied", "at": now - 600}])
        _append_audit_rows(
            self.state_dir,
            [
                {"recorded_at": now - 120, "batch_id": "hist-1", "article_id": "cairn:guides/retry.md", "action": "created", "title": "Retry Policy", "folder": "cairn/guides"},
                {"recorded_at": now - 110, "batch_id": "hist-1", "article_id": "personal:notes/a.md", "action": "updated", "title": "Local Notes", "folder": "personal/notes"},
            ],
        )
        cli = self.root / "fake-kb-digest"
        _make_fake_cli(cli, self._healthy_cli_payload())

        doc = self.mod.build_document(
            {"pluginID": "com.xingyu.kb-digest", "configuration": {"homeDir": str(self.state_dir), "cliPath": str(cli)}},
            now=now,
            plist_path=self.fake_plist,
        )
        self._assert_valid_dashboard_document(doc)
        self.assertEqual(doc["lifecycle"]["kind"], "ready")
        self.assertEqual([b["id"] for b in doc["blocks"]], ["overview", "daily_activity"])
        # First run seeds write watermarks so historical batches never flood.
        self.assertEqual(doc["notifications"], [])
        tiles = {t["id"]: t for t in doc["blocks"][0]["tiles"]}
        self.assertEqual(tiles["status"]["primary"]["display"]["text"]["translations"]["zh-Hans"], "运行中")
        self.assertEqual(tiles["today"]["primary"]["value"], 2)
        self.assertEqual(tiles["queue"]["primary"]["value"], 1)
        self.assertEqual(tiles["last_7d"]["primary"]["value"], 2)

        # Second run with no new writes produces zero notifications.
        doc2 = self.mod.build_document(
            {"pluginID": "com.xingyu.kb-digest", "configuration": {"homeDir": str(self.state_dir), "cliPath": str(cli)}},
            now=now + 30,
            plist_path=self.fake_plist,
        )
        self._assert_valid_dashboard_document(doc2)
        self.assertEqual(doc2["notifications"], [])

        # Third run adds a new 2-file batch -> emits 1 grouped kb-written notification.
        _append_audit_rows(
            self.state_dir,
            [
                {"recorded_at": now + 40, "batch_id": "batch-2", "article_id": "cairn:guides/auth.md", "action": "created", "title": "Auth Guide", "folder": "cairn/guides"},
                {"recorded_at": now + 41, "batch_id": "batch-2", "article_id": "cairn:guides/retry.md", "revision": 2, "action": "updated", "title": "Retry Policy", "folder": "cairn/guides"},
            ],
        )
        doc3 = self.mod.build_document(
            {"pluginID": "com.xingyu.kb-digest", "configuration": {"homeDir": str(self.state_dir), "cliPath": str(cli)}},
            now=now + 60,
            plist_path=self.fake_plist,
        )
        self._assert_valid_dashboard_document(doc3)
        self.assertEqual(len(doc3["notifications"]), 1)
        n = doc3["notifications"][0]
        self.assertEqual(n["type"], "kb-digest.kb-written")
        self.assertEqual(n["severity"], "success")
        self.assertIn("Auth Guide", n["body"]["fallback"])
        self.assertIn("Retry Policy", n["body"]["fallback"])

    def test_alerts_and_recovery_lifecycle(self) -> None:
        now = time.time()
        _write_config(self.state_dir)
        _init_state_db(
            self.state_dir,
            sessions=[
                {
                    "key": "codex:session-1234567890",
                    "updated": now - 60,
                    "last_status": "paused",
                    "failure": {"paused": True, "attempts": 3, "last_error": "timeout", "failed_at": now - 60},
                },
            ],
            publications=[("s1", {"job": "p1"})],
        )
        (self.state_dir / "launchd.stderr.log").write_text("Traceback: boom\n", encoding="utf-8")
        cli = self.root / "fake-kb-digest"
        bad_payload = self._healthy_cli_payload()
        bad_payload["scheduler"] = {"platform": "darwin", "status": "warn", "installed": True, "loaded": False, "summary": "launchd not loaded"}
        bad_payload["pending_publications"] = 1
        _make_fake_cli(cli, bad_payload)

        # First run emits currently active critical alerts even while seeding write watermarks.
        doc = self.mod.build_document(
            {"pluginID": "com.xingyu.kb-digest", "configuration": {"homeDir": str(self.state_dir), "cliPath": str(cli)}},
            now=now,
            plist_path=self.fake_plist,
        )
        self._assert_valid_dashboard_document(doc)
        types = [n["type"] for n in doc["notifications"]]
        self.assertIn("kb-digest.session-paused", types)
        self.assertIn("kb-digest.health-alert", types)
        self.assertEqual(doc["blocks"][1]["header"]["trailingStatus"]["status"]["kind"], "alert")

        # Repeat with identical alerts -> deduplicated (0 new notifications).
        doc_dup = self.mod.build_document(
            {"pluginID": "com.xingyu.kb-digest", "configuration": {"homeDir": str(self.state_dir), "cliPath": str(cli)}},
            now=now + 10,
            plist_path=self.fake_plist,
        )
        self._assert_valid_dashboard_document(doc_dup)
        self.assertEqual(doc_dup["notifications"], [])

        # Add an errored session and conflict receipt -> emits run-warning notifications.
        _init_state_db(
            self.state_dir,
            sessions=[
                {
                    "key": "codex:session-1234567890",
                    "updated": now - 60,
                    "last_status": "paused",
                    "failure": {"paused": True, "attempts": 3, "last_error": "timeout", "failed_at": now - 60},
                },
                {
                    "key": "pi:session-abcdef",
                    "updated": now + 15,
                    "last_status": "error",
                    "failure": {"paused": False, "attempts": 1, "last_error": "rate limit", "failed_at": now + 15},
                },
            ],
            receipts=[{"job": "conflict-1", "status": "conflict", "at": now + 16}],
            publications=[("s1", {"job": "p1"})],
        )
        doc_warn = self.mod.build_document(
            {"pluginID": "com.xingyu.kb-digest", "configuration": {"homeDir": str(self.state_dir), "cliPath": str(cli)}},
            now=now + 20,
            plist_path=self.fake_plist,
        )
        self._assert_valid_dashboard_document(doc_warn)
        warn_types = [n["type"] for n in doc_warn["notifications"]]
        self.assertEqual(warn_types.count("kb-digest.run-warning"), 2)

        # Clear all alerts -> emits health-recovered.
        _init_state_db(self.state_dir, sessions=[], receipts=[{"job": "ok-1", "status": "applied", "at": now + 40}])
        (self.state_dir / "launchd.stderr.log").write_text("", encoding="utf-8")
        _make_fake_cli(cli, self._healthy_cli_payload())
        doc_rec = self.mod.build_document(
            {"pluginID": "com.xingyu.kb-digest", "configuration": {"homeDir": str(self.state_dir), "cliPath": str(cli)}},
            now=now + 50,
            plist_path=self.fake_plist,
        )
        self._assert_valid_dashboard_document(doc_rec)
        self.assertEqual([n["type"] for n in doc_rec["notifications"]], ["kb-digest.health-recovered"])
        self.assertEqual(doc_rec["notifications"][0]["severity"], "success")

        # Disable config -> emits warning transition.
        _write_config(self.state_dir, enabled=False)
        _make_fake_cli(cli, self._healthy_cli_payload(enabled=False))
        doc_paused = self.mod.build_document(
            {"pluginID": "com.xingyu.kb-digest", "configuration": {"homeDir": str(self.state_dir), "cliPath": str(cli)}},
            now=now + 60,
            plist_path=self.fake_plist,
        )
        self._assert_valid_dashboard_document(doc_paused)
        self.assertEqual([n["type"] for n in doc_paused["notifications"]], ["kb-digest.run-warning"])

    def test_notification_toggles_and_fallback_when_cli_missing(self) -> None:
        now = time.time()
        _write_config(self.state_dir)
        _init_state_db(self.state_dir, sessions=[{
            "key": "pi:s1",
            "updated": now,
            "last_status": "paused",
            "failure": {"paused": True, "attempts": 3, "last_error": "boom", "failed_at": now},
        }])
        doc = self.mod.build_document(
            {
                "pluginID": "com.xingyu.kb-digest",
                "configuration": {
                    "homeDir": str(self.state_dir),
                    "cliPath": str(self.root / "does-not-exist"),
                    "notifyOnWrites": False,
                    "notifyOnAlerts": False,
                },
            },
            now=now,
            plist_path=self.fake_plist,
        )
        self._assert_valid_dashboard_document(doc)
        self.assertEqual(doc["lifecycle"]["kind"], "ready")
        self.assertEqual(doc["notifications"], [])
        tiles = {t["id"]: t for t in doc["blocks"][0]["tiles"]}
        self.assertEqual(tiles["queue"]["primary"]["kind"], "text")
        self.assertEqual(tiles["queue"]["primary"]["display"]["text"]["fallback"], "--")

    def test_subprocess_runs_under_current_and_system_python(self) -> None:
        _write_config(self.state_dir)
        _init_state_db(self.state_dir)
        cli = self.root / "fake-kb-digest"
        _make_fake_cli(cli, self._healthy_cli_payload())
        req = json.dumps({
            "protocolVersion": 1,
            "type": "dashboard",
            "pluginID": "com.xingyu.kb-digest",
            "configuration": {"homeDir": str(self.state_dir), "cliPath": str(cli)},
        }) + "\n"
        interpreters = [sys.executable]
        if Path("/usr/bin/python3").is_file() and sys.executable != "/usr/bin/python3":
            interpreters.append("/usr/bin/python3")
        for interp in interpreters:
            proc = subprocess.run(
                [interp, str(PLUGIN_BIN)],
                input=req,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(self.root)},
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"{interp} stderr={proc.stderr}")
            self.assertEqual(proc.stderr, "")
            doc = json.loads(proc.stdout)
            self._assert_valid_dashboard_document(doc)
            self.assertEqual(doc["pluginID"], "com.xingyu.kb-digest")
            self.assertEqual(doc["lifecycle"]["kind"], "ready")
            self.assertEqual(len(doc["blocks"]), 2)


if __name__ == "__main__":
    unittest.main()
