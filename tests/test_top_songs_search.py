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

from mimizam.src.database_base import DatabaseConfig, select_top_songs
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
        for sid in ("s_a", "s_b", "s_c", "s_d"):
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
