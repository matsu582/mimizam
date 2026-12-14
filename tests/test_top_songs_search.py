"""search_fingerprints(top_songs=N) の回帰テスト

一致行の数が多い上位 N 曲だけを DB 側で選び、その曲の行だけを返すこと。
多重度（同一ハッシュが複数の query_time に出る）を保つこと。top_songs=None は
従来どおり全曲の行を返すこと。SQLite は常に、他 backend は環境変数で接続先を
与えたときだけ実行する（MIMIZAM_TEST_PG_HOST / MIMIZAM_TEST_MYSQL_PORT /
MIMIZAM_TEST_MARIADB_PORT / MIMIZAM_TEST_ES_PORT。DB 名は MIMIZAM_TEST_*_DB で変えられる）。
"""

import os
import tempfile
import unittest
import uuid
from unittest.mock import Mock

from mimizam.src.database_base import (
    DatabaseConfig, SELECTOR_HASH_FLAG, is_selector_hash, select_top_songs,
    select_top_songs_by_ratio,
)
from mimizam.src.audio_fingerprinter import HashGenerator, Peak
from mimizam.src.fingerprint_database import FingerprintMatcher

from mimizam import Fingerprint, FingerprintDatabase, Song, create_sqlite_config


def _fill(db):
    # s_a: 一致 3 行、s_b: 2 行、s_c: 1 行、s_d: 一致なし
    rows = {
        "s_a": [(100, 1.0), (101, 2.0), (102, 3.0), (900, 4.0)],
        "s_b": [(100, 5.0), (101, 6.0)],
        "s_c": [(102, 7.0)],
        "s_d": [(900, 8.0)],
    }
    for sid, fps in rows.items():
        db.add_song(Song(id=sid, title=sid, artist="a", file_path=f"/{sid}.wav"))
        db.add_fingerprints(sid, [Fingerprint(hash_value=h, time_offset=t, song_id=sid) for h, t in fps])


SEL = SELECTOR_HASH_FLAG
RATIO_SONGS = ("r_long", "r_short")


def _fill_ratio(db):
    # r_long: 4 点ハッシュ 100 行のうち 3 行が一致（0.03）、r_short: 2 行のうち 2 行が一致（1.0）
    rows = {
        "r_long": [(SEL | k, float(k)) for k in range(1, 101)] + [(7000, 1.0)],
        "r_short": [(SEL | 1, 0.0), (SEL | 2, 0.0), (7000, 2.0)],
    }
    for sid, fps in rows.items():
        db.add_song(Song(id=sid, title=sid, artist="a", file_path=f"/{sid}.wav"))
        db.add_fingerprints(sid, [Fingerprint(hash_value=h, time_offset=t, song_id=sid) for h, t in fps])


RATIO_QUERY = [
    Fingerprint(hash_value=SEL | 1, time_offset=0.1, song_id=""),
    Fingerprint(hash_value=SEL | 2, time_offset=0.2, song_id=""),
    Fingerprint(hash_value=SEL | 3, time_offset=0.3, song_id=""),
    Fingerprint(hash_value=7000, time_offset=0.5, song_id=""),
]


QUERY = [
    Fingerprint(hash_value=100, time_offset=0.5, song_id=""),
    Fingerprint(hash_value=100, time_offset=0.7, song_id=""),
    Fingerprint(hash_value=101, time_offset=1.5, song_id=""),
    Fingerprint(hash_value=102, time_offset=2.5, song_id=""),
]


class _TopSongsContract:
    def make_config(self) -> DatabaseConfig:
        raise NotImplementedError

    def setUp(self):
        self.db = FingerprintDatabase(self.make_config())
        _fill(self.db)

    def tearDown(self):
        for sid in ("s_a", "s_b", "s_c", "s_d") + RATIO_SONGS:
            try:
                self.db.delete_song(sid)
            except Exception:
                pass
        self.db.disconnect()

    def test_none_returns_all_matching_songs(self):
        m = self.db.search_fingerprints(QUERY)
        self.assertEqual(set(m), {"s_a", "s_b", "s_c"})

    def test_top_songs_keeps_only_highest_counts(self):
        m = self.db.search_fingerprints(QUERY, top_songs=2)
        self.assertEqual(set(m), {"s_a", "s_b"})
        # hash=100 はクエリに 2 回出るので、s_a は 2+1+1=4 ペア
        self.assertEqual(len(m["s_a"]), 4)
        self.assertEqual(sorted(q for q, d in m["s_a"] if d == 1.0), [0.5, 0.7])
        self.assertEqual(len(m["s_b"]), 3)

    def test_top_songs_one(self):
        m = self.db.search_fingerprints(QUERY, top_songs=1)
        self.assertEqual(list(m), ["s_a"])

    def test_selector_ratio_picks_short_song_over_long(self):
        """4 点ハッシュの一致行の数ではなく、曲の 4 点ハッシュの行の数で割った比で選ぶ"""
        _fill_ratio(self.db)
        m = self.db.search_fingerprints(RATIO_QUERY, top_songs=1)
        self.assertEqual(list(m), ["r_short"])
        # 返すのは照合用（12/3）の行だけで、4 点ハッシュの行は含めない
        self.assertEqual(m["r_short"], [(0.5, 2.0)])

    def test_selector_count_survives_song_update(self):
        """add_song で曲の情報を上書きしても、4 点ハッシュの行の数を失わない"""
        _fill_ratio(self.db)
        self.db.add_song(Song(id="r_short", title="new", artist="a", file_path="/r_short.wav"))
        m = self.db.search_fingerprints(RATIO_QUERY, top_songs=1)
        self.assertEqual(list(m), ["r_short"])

    def test_all_rows_exclude_selector_rows(self):
        _fill_ratio(self.db)
        m = self.db.search_fingerprints(RATIO_QUERY)
        self.assertEqual(m, {"r_long": [(0.5, 1.0)], "r_short": [(0.5, 2.0)]})

    def test_fallback_to_match_counts_without_selector_match(self):
        """4 点ハッシュが 1 つも一致しないときは 12/3 の一致行の数で選ぶ"""
        q = QUERY + [Fingerprint(hash_value=SEL | 999, time_offset=0.0, song_id="")]
        m = self.db.search_fingerprints(q, top_songs=1)
        self.assertEqual(list(m), ["s_a"])

    def test_no_match_returns_empty(self):
        q = [Fingerprint(hash_value=12345, time_offset=0.0, song_id="")]
        self.assertEqual(self.db.search_fingerprints(q, top_songs=5), {})


class TestSQLiteTopSongs(_TopSongsContract, unittest.TestCase):
    def make_config(self):
        self._tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self._tmp.close()
        self.addCleanup(lambda: os.path.exists(self._tmp.name) and os.unlink(self._tmp.name))
        return create_sqlite_config(self._tmp.name)

    def test_many_query_hashes_and_songs_beyond_variable_limit(self):
        """クエリのハッシュと曲の数が SQLite の変数枠 999 を超えても漏れない"""
        songs = [f"m{i:04d}" for i in range(600)]
        for i, sid in enumerate(songs):
            self.db.add_song(Song(id=sid, title=sid, artist="a", file_path=f"/{sid}.wav"))
            self.db.add_fingerprints(sid, [Fingerprint(hash_value=5000 + k, time_offset=float(k), song_id=sid)
                                           for k in range(i % 7 + 1)])
        q = [Fingerprint(hash_value=5000 + k, time_offset=float(k), song_id="") for k in range(2000)]
        m = self.db.search_fingerprints(q, top_songs=550)
        self.assertEqual(len(m), 550)
        full = self.db.search_fingerprints(q)
        for sid in m:
            self.assertEqual(sorted(m[sid]), sorted(full[sid]))


def _env_case(name, env, build):
    value = os.environ.get(env)

    @unittest.skipUnless(value, f"{env} が未設定")
    class Case(_TopSongsContract, unittest.TestCase):
        def make_config(self):
            return build(value)
    Case.__name__ = Case.__qualname__ = name
    return Case


TestPostgreSQLTopSongs = _env_case("TestPostgreSQLTopSongs", "MIMIZAM_TEST_PG_HOST", lambda v: DatabaseConfig(
    backend="postgres", host=v, database=os.environ.get("MIMIZAM_TEST_PG_DB", "mimizam_test"),
    username=os.environ.get("MIMIZAM_TEST_PG_USER", os.environ.get("USER")), password=os.environ.get("MIMIZAM_TEST_PG_PASSWORD")))
TestMySQLTopSongs = _env_case("TestMySQLTopSongs", "MIMIZAM_TEST_MYSQL_PORT", lambda v: DatabaseConfig(
    backend="mysql", host="127.0.0.1", port=int(v), database=os.environ.get("MIMIZAM_TEST_MYSQL_DB", "mimizam"), username="root", password=os.environ.get("MIMIZAM_TEST_MYSQL_PASSWORD")))
TestMariaDBTopSongs = _env_case("TestMariaDBTopSongs", "MIMIZAM_TEST_MARIADB_PORT", lambda v: DatabaseConfig(
    backend="mariadb", host="127.0.0.1", port=int(v), database=os.environ.get("MIMIZAM_TEST_MARIADB_DB", "mimizam"), username="root", password=os.environ.get("MIMIZAM_TEST_MARIADB_PASSWORD")))
TestElasticsearchTopSongs = _env_case("TestElasticsearchTopSongs", "MIMIZAM_TEST_ES_PORT", lambda v: DatabaseConfig(
    backend="elasticsearch", host="localhost", port=int(v), index_name=f"topsongs_{uuid.uuid4().hex[:8]}"))


class TestSelectTopSongs(unittest.TestCase):
    def test_ties_break_by_song_id(self):
        self.assertEqual(select_top_songs({"b": 2, "a": 2, "c": 3, "d": 1}, 3), ["c", "a", "b"])

    def test_ratio_then_count_then_song_id(self):
        counts = {"a": 2, "b": 4, "c": 1, "d": 5, "z": 9}
        totals = {"a": 10, "b": 20, "c": 2, "d": 100, "z": 0}
        # c=0.5, b=0.2(4 行), a=0.2(2 行), d=0.05。行の数 0 の曲は選ばない
        self.assertEqual(select_top_songs_by_ratio(counts, totals, 10), ["c", "b", "a", "d"])
        self.assertEqual(select_top_songs_by_ratio(counts, totals, 2), ["c", "b"])


class TestSQLiteSelectorMigration(unittest.TestCase):
    def test_old_db_gets_column_and_falls_back(self):
        """selector_count 列のない古い DB を開くと列が足され、検索は 12/3 の数で選ぶ"""
        import sqlite3
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        con = sqlite3.connect(tmp.name)
        con.executescript("""
            CREATE TABLE songs (id TEXT PRIMARY KEY, title TEXT NOT NULL, artist TEXT NOT NULL,
                file_path TEXT NOT NULL, duration REAL, meta TEXT, created_at TIMESTAMP);
            CREATE TABLE fingerprints (id INTEGER PRIMARY KEY AUTOINCREMENT, song_id TEXT NOT NULL,
                hash_value INTEGER NOT NULL, time_offset REAL NOT NULL, created_at TIMESTAMP);
            INSERT INTO songs (id, title, artist, file_path) VALUES ('old', 'old', 'a', '/old.wav');
            INSERT INTO fingerprints (song_id, hash_value, time_offset) VALUES ('old', 7000, 3.0);
        """)
        con.close()
        db = FingerprintDatabase(create_sqlite_config(tmp.name))
        self.addCleanup(db.disconnect)
        self.assertEqual(db.search_fingerprints(RATIO_QUERY, top_songs=5), {"old": [(0.5, 3.0)]})


def _peaks(n=60, time_scale=1.0, freq_scale=1.0):
    import random
    rng = random.Random(3)
    t = 0.0
    out = []
    for _ in range(n):
        t += rng.uniform(0.03, 0.15)
        out.append(Peak(time=t * time_scale, frequency=rng.uniform(200, 4000) * freq_scale, amplitude=0.0))
    return out


def _hashes(gen, peaks):
    import logging
    return gen._generate_hashes_from_peaks(peaks, False, logging.getLogger(__name__))


class TestSelectorHashes(unittest.TestCase):
    def test_selector_hashes_are_flagged_and_match_hashes_unchanged(self):
        peaks = _peaks()
        with_sel = _hashes(HashGenerator(), peaks)
        without = _hashes(HashGenerator(selector_target_zone_size=0), peaks)
        sel = [fp for fp in with_sel if is_selector_hash(fp.hash_value)]
        self.assertTrue(sel)
        self.assertTrue(all(fp.hash_value < (1 << 53) | SEL for fp in sel))
        self.assertEqual(
            [(fp.hash_value, fp.time_offset) for fp in with_sel if not is_selector_hash(fp.hash_value)],
            [(fp.hash_value, fp.time_offset) for fp in without],
        )
        self.assertFalse(any(is_selector_hash(fp.hash_value) for fp in without))

    def test_selector_hashes_invariant_to_tempo_and_pitch(self):
        base = {fp.hash_value for fp in _hashes(HashGenerator(), _peaks()) if is_selector_hash(fp.hash_value)}
        moved = {fp.hash_value for fp in _hashes(HashGenerator(), _peaks(time_scale=1.25, freq_scale=0.8))
                 if is_selector_hash(fp.hash_value)}
        self.assertGreater(len(base & moved) / len(base), 0.95)


class TestMatchIndependentOfRowOrder(unittest.TestCase):
    def test_same_result_for_shuffled_pairs(self):
        """DB が返す行の順序（backend・実行ごとに違う）で照合結果が変わらない"""
        import random
        rng = random.Random(0)
        true_pairs = [(0.05 * i, 10.0 + 0.05 * i * 1.07) for i in range(80)]
        # この規模では並びを変えると _fit_scale_offset の結果が変わる（並びをそろえない場合）
        noise = [(rng.uniform(0, 20), rng.uniform(0, 200)) for _ in range(3000)]
        base = true_pairs + noise
        results = []
        for seed in range(8):
            pairs = base[:]
            random.Random(seed).shuffle(pairs)
            db = Mock()
            db.search_fingerprints.return_value = {"s1": pairs}
            db.get_songs.return_value = {}
            m = FingerprintMatcher(db)._find_matches(QUERY, 3, 5)
            results.append([(r["song_id"], r["confidence"], r["match_count"]) for r in m])
        self.assertTrue(all(r == results[0] for r in results))


class TestSlopeSamplingWithDuplicateQueryTimes(unittest.TestCase):
    def test_true_line_found_when_each_query_time_has_noise_pair(self):
        """各 query_time に真の組と偶然の組が 1 つずつあっても、整列後のサンプリングで真の組を落とさない"""
        import random
        rng = random.Random(1)
        pairs = []
        for i in range(300):
            q = 0.1 * i
            pairs.append((q, 50 + q * 1.05))
            pairs.append((q, rng.uniform(0, 40)))
        slope, _, inliers = FingerprintMatcher(Mock())._fit_scale_offset(sorted(pairs))
        self.assertAlmostEqual(slope, 1.05, places=2)
        self.assertGreaterEqual(len(inliers), 290)


class TestMatcherPassesCandidateSongs(unittest.TestCase):
    def test_find_matches_uses_candidate_songs(self):
        db = Mock()
        db.search_fingerprints.return_value = {}
        matcher = FingerprintMatcher(db)
        self.assertEqual(matcher.candidate_songs, 50)
        matcher.candidate_songs = 7
        matcher.find_matches(QUERY)
        db.search_fingerprints.assert_called_once_with(QUERY, top_songs=7)


if __name__ == "__main__":
    unittest.main()
