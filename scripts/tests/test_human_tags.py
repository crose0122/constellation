import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memoryvault import db
from memoryvault.tag import human_tag_manifest, has_human_tags, load_schema, store_human_tags, store_tags


class HumanTagTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.init(Path(self.tmp.name) / "test.db")
        self.conn.execute(
            "INSERT INTO photos(sha256,status,created_at) VALUES ('abc','tagged','now')"
        )
        self.photo_id = self.conn.execute("SELECT id FROM photos").fetchone()[0]
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_human_tag_survives_machine_retag_and_is_manifested(self):
        schema = load_schema()
        dimension = "occasion"  # the tagger writes this one; "people" it never does
        allowed = schema["dimensions"][dimension]["values"]
        machine_value = allowed[0]
        human_value = allowed[-1]
        store_tags(self.conn, self.photo_id, {dimension: machine_value}, schema, None)
        store_human_tags(self.conn, self.photo_id, {dimension: human_value})

        self.assertTrue(has_human_tags(self.conn, self.photo_id, dimension))
        store_tags(self.conn, self.photo_id, {dimension: machine_value}, schema, None, replace=True)
        values = [r[0] for r in self.conn.execute(
            "SELECT value FROM tags WHERE photo_id=? AND dimension=?", (self.photo_id, dimension)
        )]
        self.assertEqual(values, [human_value])
        manifest = human_tag_manifest(self.conn, self.photo_id)
        self.assertEqual(len(manifest), 1)
        self.assertEqual(manifest[0]["source"], "human")
        self.assertEqual(manifest[0]["value"], human_value)

    def _rows(self, dimension):
        return [tuple(r) for r in self.conn.execute(
            "SELECT value, source FROM tags WHERE photo_id=? AND dimension=? ORDER BY value",
            (self.photo_id, dimension))]

    def test_human_year_survives_the_photo_date(self):
        schema = load_schema()
        for year in ("1987", "2024"):  # different from, then equal to, the EXIF year
            with self.subTest(year=year):
                store_human_tags(self.conn, self.photo_id, {"year": year})
                store_tags(self.conn, self.photo_id, {}, schema, "2024-05-01", replace=True)
                self.assertEqual(self._rows("year"), [(year, "human")])

    def test_correction_replaces_the_machine_tag_at_once(self):
        schema = load_schema()
        dimension = "occasion"  # the tagger writes this one; "people" it never does
        allowed = schema["dimensions"][dimension]["values"]
        store_tags(self.conn, self.photo_id, {dimension: allowed[0]}, schema, None)
        store_human_tags(self.conn, self.photo_id, {dimension: allowed[-1]})
        self.assertEqual(self._rows(dimension), [(allowed[-1], "human")])

    def test_correction_clears_the_pets_rollup_too(self):
        self.conn.execute(
            "INSERT INTO tags(photo_id,dimension,value,model_version) "
            "VALUES (?,'pets','Pets','rollup-1.0')", (self.photo_id,))
        store_human_tags(self.conn, self.photo_id, {"pets": "No Pets"})
        store_tags(self.conn, self.photo_id, {"pets": "Dog"}, load_schema(), None, replace=True)
        self.assertEqual(self._rows("pets"), [("No Pets", "human")])

    def test_unsupported_corrections_change_nothing(self):
        store_human_tags(self.conn, self.photo_id, {"year": "1987"})
        for bad in ({"people": "Bailey"}, {"curation": "Trash"}, {"occasion": []},
                    {"occasion": None}, {"occasion": "Not A Value"}, {"year": "87"},
                    {"year": "2024", "people": "Bailey"},
                    # more values than the schema lets the dimension hold
                    {"occasion": ["Graduation", "Birthday"]},
                    {"emotion": ["Joyful", "Tender", "Funny", "Proud", "Chaotic"]},
                    {"year": ["1999", "2004"]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                store_human_tags(self.conn, self.photo_id, bad)
        self.assertEqual([tuple(r) for r in self.conn.execute(
            "SELECT dimension, value, source FROM tags")], [("year", "1987", "human")])

    def test_legacy_tags_table_gets_additive_migration(self):
        legacy_path = Path(self.tmp.name) / "legacy.db"
        import sqlite3
        legacy = sqlite3.connect(legacy_path)
        legacy.execute(
            "CREATE TABLE tags(photo_id INTEGER,dimension TEXT,value TEXT,confidence REAL,"
            "model_version TEXT,PRIMARY KEY(photo_id,dimension,value))"
        )
        legacy.execute(
            "INSERT INTO tags VALUES (1,'legacy','value',0.5,'old-model')"
        )
        legacy.commit()
        legacy.close()
        migrated = db.init(legacy_path)
        columns = [r[1] for r in migrated.execute("PRAGMA table_info(tags)")]
        self.assertIn("source", columns)
        self.assertEqual(migrated.execute(
            "SELECT source FROM tags WHERE dimension='legacy'"
        ).fetchone()[0], "machine")
        migrated.close()

    def test_existing_database_migration_defaults_to_machine(self):
        source = self.conn.execute("PRAGMA table_info(tags)").fetchall()
        self.assertIn("source", [r[1] for r in source])
        self.conn.execute(
            "INSERT INTO tags(photo_id,dimension,value,model_version) VALUES (?,?,?,?)",
            (self.photo_id, "legacy", "value", "old-model"),
        )
        self.assertEqual(self.conn.execute(
            "SELECT source FROM tags WHERE dimension='legacy'"
        ).fetchone()[0], "machine")


if __name__ == "__main__":
    unittest.main()
