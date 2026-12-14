"""
データベースバックエンドの基底クラスとデータ構造

音声指紋用データベースの共通インターフェースを定義
"""

from abc import ABC, abstractmethod
from typing import List, Optional, Dict, Any, Tuple
import logging
from dataclasses import dataclass


@dataclass
class Fingerprint:
    """音声フィンガープリントハッシュを表現"""
    hash_value: int
    time_offset: float
    song_id: Optional[str] = None


def group_query_times(
    query_fingerprints: List['Fingerprint'],
) -> Dict[int, List[float]]:
    """クエリ指紋を hash_value -> query_time群 に集約する

    同一ハッシュが複数のquery_timeに現れる多重度を保持するためのヘルパ。
    dict(``{hash: time}``)化すると最後の1件しか残らず、match_count・
    時間整列・信頼度が歪むため、各ハッシュに紐づく全query_timeをリストで
    保持する。DB検索側はこのキー集合(distinctなハッシュ)で候補を引き、
    返り行ごとに該当する全query_timeへ展開して多重度を復元する。

    Args:
        query_fingerprints: クエリフィンガープリントのリスト

    Returns:
        hash_value をキー、query_time(float)のリストを値とする辞書
    """
    grouped: Dict[int, List[float]] = {}
    for fp in query_fingerprints:
        grouped.setdefault(fp.hash_value, []).append(float(fp.time_offset))
    return grouped


def select_top_songs(counts: Dict[str, int], top_songs: int) -> List[str]:
    """曲ごとの一致行数から上位 top_songs 曲を選ぶ（同数は song_id 順）"""
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [song_id for song_id, _ in ranked[:top_songs]]


# 候補の曲を選ぶ 1 段目の 4 点ハッシュの印（bit 62）。12/3 の照合用ハッシュ（32bit）と
# 同じ表・index に入れ、検索でこの印で分ける。
SELECTOR_HASH_FLAG = 1 << 62


def is_selector_hash(hash_value: int) -> bool:
    """1 段目（候補選び）の 4 点ハッシュなら True（整数でないハッシュは照合用とみなす）"""
    try:
        return (int(hash_value) >> 62) & 1 == 1
    except (TypeError, ValueError):
        return False


def split_query_fingerprints(
    query_fingerprints: List['Fingerprint'],
) -> Tuple[List['Fingerprint'], List[int]]:
    """クエリ指紋を、照合用（12/3）の指紋と、1 段目の 4 点ハッシュ（重複なし）に分ける"""
    match_fps: List[Fingerprint] = []
    selector: Dict[int, None] = {}
    for fp in query_fingerprints:
        if is_selector_hash(fp.hash_value):
            selector[int(fp.hash_value)] = None
        else:
            match_fps.append(fp)
    return match_fps, list(selector)


def count_selector_hashes(fingerprints: List['Fingerprint']) -> int:
    """1 段目の 4 点ハッシュの行の数（曲ごとの比で使う分母）"""
    return sum(1 for fp in fingerprints if is_selector_hash(fp.hash_value))


def select_top_songs_by_ratio(
    counts: Dict[str, int], totals: Dict[str, int], top_songs: int,
) -> List[str]:
    """4 点ハッシュの一致行 ÷ その曲の 4 点ハッシュの行の数 で上位 top_songs 曲を選ぶ

    一致行の数そのままだと、長い曲やよく出るハッシュの多い曲が偶然の一致だけで
    上位を占め、真の曲が落ちる。比が同じなら一致行の多い曲、次に song_id 順。
    """
    ranked = sorted(
        ((sid, c, totals.get(sid) or 0) for sid, c in counts.items()),
        key=lambda x: (-(x[1] / x[2]) if x[2] > 0 else 0.0, -x[1], x[0]),
    )
    return [sid for sid, c, t in ranked if t > 0][:top_songs]


@dataclass
class Song:
    """データベース内の楽曲を表現"""
    id: str
    title: str
    artist: str
    file_path: str
    duration: Optional[float] = None
    meta: Optional[dict] = None
    created_at: Optional[str] = None


@dataclass
class Video:
    """データベース内の映像を表現"""
    id: str
    title: str
    file_path: str
    duration: Optional[float] = None
    frame_count: Optional[int] = None
    created_at: Optional[str] = None


@dataclass
class DatabaseConfig:
    """データベース接続設定"""
    backend: str  # 'sqlite', 'mysql', 'postgres', 'elasticsearch'
    host: Optional[str] = None
    port: Optional[int] = None
    database: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    file_path: Optional[str] = None  # SQLite用
    
    # Elasticsearch固有の設定
    index_name: Optional[str] = None
    ca_certs: Optional[str] = None
    verify_certs: bool = True
    
    # Elasticsearchインデックス設定
    es_songs_shards: int = 1
    es_songs_replicas: int = 0
    es_fingerprints_shards: int = 3
    es_fingerprints_replicas: int = 0
    # 書き込み時にインデックスをrefreshし、追加データを即座に検索可能にする。
    # これにより検索時の毎回refresh（本番レイテンシ悪化）を不要にする。
    es_refresh_on_write: bool = True
    # 検索時にrefreshを打つか。書き込み時refreshに任せる場合はFalse推奨。
    es_refresh_on_search: bool = False
    
    # 接続プール設定
    pool_size: int = 5
    pool_timeout: int = 30


class DatabaseBackend(ABC):
    """
    データベースバックエンドの抽象基底クラス
    
    エラーハンドリング契約:
    - 起動時のライフサイクル述語 (connect, create_tables):
      成功可否を bool で返す。例外は投げない。
    - データ変更メソッド (add_song, add_fingerprints, delete_song,
      add_video, add_frame_fingerprints, delete_video):
      成功時は True を返し、失敗時は DatabaseError を送出する（bool返却で
      失敗を潰さない。読み取り経路と同じ「失敗＝例外」に統一）。
    - クエリメソッド (search_fingerprints, get_song, list_songs, get_database_stats, get_fingerprints_by_song):
      成功時は適切なデータを返す。致命的エラー時は例外を投げる可能性がある。
    """
    
    def __init__(self, config: DatabaseConfig):
        self.config = config
        self.logger = logging.getLogger(__name__)
    
    
    @abstractmethod
    def connect(self) -> bool:
        """
        データベースに接続
        
        Returns:
            成功時True、失敗時False。例外は投げない。
        """
        pass
    
    @abstractmethod
    def disconnect(self) -> None:
        """データベースから切断"""
        pass
    
    @abstractmethod
    def create_tables(self) -> bool:
        """
        必要なテーブル/インデックスを作成
        
        Returns:
            成功時True、失敗時False。例外は投げない。
        """
        pass
    
    @abstractmethod
    def add_song(self, song: Song) -> bool:
        """
        楽曲を追加
        
        Returns:
            成功時True。

        Raises:
            DatabaseError: 追加に失敗した場合。
        """
        pass
    
    @abstractmethod
    def add_fingerprints(self, song_id: str, fingerprints: List[Fingerprint]) -> bool:
        """
        フィンガープリントを追加
        
        Returns:
            成功時True。

        Raises:
            DatabaseError: 追加に失敗した場合。
        """
        pass
    
    @abstractmethod
    def delete_song(self, song_id: str) -> bool:
        """
        楽曲を削除
        
        Returns:
            成功時True。

        Raises:
            DatabaseError: 削除に失敗した場合。
        """
        pass
    
    @abstractmethod
    def search_fingerprints(
        self, query_fingerprints: List[Fingerprint],
        top_songs: Optional[int] = None,
    ) -> Dict[str, List[Tuple[float, float]]]:
        """フィンガープリントを検索。致命的エラー時は例外を投げる可能性がある。

        Args:
            query_fingerprints: クエリ指紋
            top_songs: 指定時は、1 段目の 4 点ハッシュの一致行 ÷ 曲の 4 点ハッシュの
                行の数 で上位 top_songs 曲をDB側で選び、その曲の照合用（12/3）の行だけを
                返す（比が同じなら一致行の多い順、次に song_id 順）。4 点ハッシュが
                1 つも一致しないときは、12/3 の一致行の数で選ぶ。
                None なら照合用の一致した全行を返す。

        Returns:
            song_id -> (query_time, db_time) のリスト。4 点ハッシュの行は含めない。
        """
        pass
    
    @abstractmethod
    def get_song(self, song_id: str) -> Optional[Song]:
        """楽曲情報を取得。致命的エラー時は例外を投げる可能性がある。"""
        pass

    def get_songs(self, song_ids: List[str]) -> Dict[str, Optional[Song]]:
        """複数楽曲をまとめて取得する。

        既定実装は ``get_song`` のループ（後方互換用フォールバック）。
        各バックエンドは ``WHERE id IN (...)`` / ``ANY`` / ``_mget`` 等で
        1回の問い合わせに集約するようオーバーライドすること。
        重複IDは一度だけ引き、入力順を保持したマップを返す。
        """
        result: Dict[str, Optional[Song]] = {}
        for song_id in dict.fromkeys(song_ids):  # 重複排除・順序保持
            result[song_id] = self.get_song(song_id)
        return result

    @abstractmethod
    def list_songs(self) -> List[Song]:
        """全楽曲をリスト表示。致命的エラー時は例外を投げる可能性がある。"""
        pass
    
    @abstractmethod
    def get_database_stats(self) -> Dict[str, int]:
        """データベース統計を取得。致命的エラー時は例外を投げる可能性がある。"""
        pass

    @abstractmethod
    def get_fingerprints_by_song(self, song_id: str) -> List[Fingerprint]:
        """指定した楽曲のフィンガープリントを取得。致命的エラー時は例外を投げる可能性がある。"""
        pass

    # ===== 映像指紋メソッド =====
    # デフォルト実装はNotImplementedError。各バックエンドで上書きして使用。

    def add_video(self, video: 'Video') -> bool:
        """映像メタデータを追加"""
        raise NotImplementedError("This backend does not support video fingerprinting")

    def add_frame_fingerprints(
        self, video_id: str,
        frames: List[Tuple[int, float, bytes]]
    ) -> bool:
        """フレーム単位指紋を一括保存（各要素は(frame_index, timestamp, fp_bytes)）"""
        raise NotImplementedError("This backend does not support video fingerprinting")

    def search_frame_candidates(
        self, query_fps: List[bytes], dimensions: int,
        k_per_query: int = 10, sim_threshold: float = 0.4
    ) -> Dict[str, Dict[str, float]]:
        """クエリ各フレームのANN近傍から映像別の得票・類似度を集計

        戻り値: {video_id: {"votes": 得票数, "score_sum": 類似度合計}}
        """
        raise NotImplementedError("This backend does not support video fingerprinting")

    def get_frame_fingerprints(
        self, video_id: str
    ) -> List[Tuple[int, float, bytes]]:
        """指定映像のフレーム指紋を取得"""
        raise NotImplementedError("This backend does not support video fingerprinting")

    def get_frame_fingerprints_batch(
        self, video_ids: List[str]
    ) -> Dict[str, List[Tuple[int, float, bytes]]]:
        """複数映像のフレーム指紋をまとめて取得

        デフォルトは個別取得へのフォールバック。
        リモートDBのバックエンドは1クエリ実装でオーバーライドする。
        """
        return {
            vid: self.get_frame_fingerprints(vid)
            for vid in video_ids
        }

    def get_video(self, video_id: str) -> Optional['Video']:
        """映像情報を取得"""
        raise NotImplementedError("This backend does not support video fingerprinting")

    def list_videos(self) -> List['Video']:
        """全映像をリスト取得"""
        raise NotImplementedError("This backend does not support video fingerprinting")

    def get_videos(
        self, video_ids: List[str]
    ) -> Dict[str, Optional['Video']]:
        """複数映像のメタデータをまとめて取得

        デフォルトは個別取得へのフォールバック（N+1）。リモートDBのバックエンドは
        1クエリ実装でオーバーライドし、候補ごとの往復を避ける。
        """
        return {vid: self.get_video(vid) for vid in video_ids}

    def delete_video(self, video_id: str) -> bool:
        """映像と関連指紋を削除"""
        raise NotImplementedError("This backend does not support video fingerprinting")

    def add_frame_descriptors(
        self, video_id: str,
        frames: List[Tuple[int, float, bytes, int]],
    ) -> bool:
        """フレーム単位AKAZE記述子を保存（再生成用）"""
        raise NotImplementedError("This backend does not support video fingerprinting")

    def get_frame_descriptors(
        self, video_id: str,
        frame_indices: Optional[List[int]] = None,
    ) -> List[Tuple[int, float, bytes, int]]:
        """指定映像のフレーム記述子を取得

        frame_indices を渡すと、そのフレームインデックスの記述子だけを返す
        （幾何検証で必要なフレームに限定した読み込み高速化用）。None なら全件。
        """
        raise NotImplementedError("This backend does not support video fingerprinting")

    def get_all_frame_descriptors(
        self,
    ) -> Dict[str, List[Tuple[int, float, bytes, int]]]:
        """全映像のフレーム記述子を取得"""
        raise NotImplementedError("This backend does not support video fingerprinting")

    def get_video_stats(self) -> Dict[str, int]:
        """映像指紋の統計を取得"""
        raise NotImplementedError("This backend does not support video fingerprinting")


# エクスポートするシンボルを定義
__all__ = [
    'Fingerprint',
    'Song',
    'Video',
    'DatabaseConfig',
    'DatabaseBackend',
    'group_query_times',
]
