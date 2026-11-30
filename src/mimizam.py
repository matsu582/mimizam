"""
Mimizam - 音声・映像指紋システム

AudioFingerprinter、FingerprintDatabase、FingerprintMatcherを統合し、
音楽の追加、検索、管理機能を提供する高レベルAPIを提供。
VideoFingerprinterによる映像指紋機能も統合。
"""

import os
import uuid
import math
import shutil
import logging
import tempfile
import subprocess
import time
from typing import List, Optional, Dict, Any, Tuple, TYPE_CHECKING
from pathlib import Path
import json

import numpy as np

from .audio_fingerprinter import AudioFingerprinter
from .fingerprint_database import FingerprintDatabase, FingerprintMatcher
from .database_base import DatabaseConfig, Song, Fingerprint, Video
from .exceptions import MimizamError, DatabaseError, AudioProcessingError

if TYPE_CHECKING:
    from .video_database import VideoFingerprintDatabase


class Mimizam:
    """Shazam風音声指紋のメインクラス"""
    
    def __init__(self, config: Optional[DatabaseConfig] = None, 
                 fingerprinter_config: Optional[Dict[str, Any]] = None,
                 matcher_config: Optional[Dict[str, Any]] = None):
        """
        Mimizamシステムを初期化
        
        Args:
            config: データベース設定。Noneの場合はデフォルトのSQLite設定を使用
            fingerprinter_config: AudioFingerprinterの設定パラメータ
            matcher_config: FingerprintMatcherの設定パラメータ
                - min_confidence: 最小信頼度スコア (float, default: 0.1)
                - max_results: 最大結果数 (int, default: 5)
        """
        self.logger = logging.getLogger(__name__)
        
        # デフォルトのfingerprinter設定
        default_fingerprinter_config = {
            'n_fft': 2048,
            'hop_length': 512,
            'sr': 22050,
            'min_amplitude': -60,
            'peak_neighborhood_size': 10,
            'audible_only': False
        }
        
        if fingerprinter_config:
            default_fingerprinter_config.update(fingerprinter_config)
        
        # デフォルトのmatcher設定
        default_matcher_config = {
            'min_confidence': 0.1,
            'max_results': 5,
        }
        
        if matcher_config:
            default_matcher_config.update(matcher_config)
        
        # コンポーネントを初期化
        self.fingerprinter = AudioFingerprinter(**default_fingerprinter_config)
        self.database = FingerprintDatabase(config)
        self.matcher = FingerprintMatcher(self.database)
        
        # Matcherの設定を適用
        self.matcher.min_confidence = default_matcher_config['min_confidence']
        self.matcher.max_results = default_matcher_config['max_results']

        self.logger.info("Mimizam system initialized")
        self.logger.info(f"Database backend: {self.database.config.backend}")
        self.logger.info(f"Matcher configuration - confidence: {default_matcher_config['min_confidence']}, max results: {default_matcher_config['max_results']}")
    
    def add_song(self, file_path: str, title: str, artist: str, 
                 song_id: Optional[str] = None,
                 meta_json: Optional[str] = None) -> Optional[str]:
        """
        音楽ファイルをシステムに追加
        
        音声ファイルから指紋を生成し、メタデータとともにデータベースに保存します。
        
        Args:
            file_path: 音声ファイルのパス
            title: 楽曲タイトル
            artist: アーティスト名
            song_id: 楽曲ID（指定しない場合は自動生成）
            meta_json: 追加のメタ情報（JSON文字列、任意）
            
        Returns:
            str: 追加に成功した場合は楽曲ID
            
        Raises:
            FileNotFoundError: 指定されたファイルが存在しない場合
            AudioProcessingError: 指紋生成に失敗、または予期しない処理失敗の場合
            DatabaseError: 楽曲・指紋の永続化に失敗した場合
        """
        try:
            # ファイルの存在確認
            if not os.path.exists(file_path):
                raise FileNotFoundError(f"Audio file not found: {file_path}")
            
            # 楽曲IDの生成
            if song_id is None:
                song_id = str(uuid.uuid4())
            
            self.logger.info(f"Adding song: {title} by {artist} ({file_path})")
            
            # 音声フィンガープリントを生成
            self.logger.debug("Generating audio fingerprints...")
            audio = self.fingerprinter.load_audio(file_path)
            fingerprints = self.fingerprinter.fingerprint_audio(audio)

            # 楽曲長は読み込んだ音声サンプル数／サンプルレートから算出する。
            sr = int(getattr(self.fingerprinter, 'sr', 22050))
            duration = len(audio) / sr if sr > 0 else None

            return self._register_fingerprints(
                fingerprints, title, artist,
                stored_path=file_path, song_id=song_id, meta_json=meta_json,
                source=file_path, duration=duration,
            )
            
        except (FileNotFoundError, MimizamError):
            # ファイル不在・既知のドメイン例外はそのまま送出（原因を握り潰さない）
            raise
        except Exception as e:
            # 予期しない失敗は握り潰さずドメイン例外として通知する
            self.logger.error(f"Error occurred while adding song: {e}")
            raise AudioProcessingError(
                "Unexpected error while adding song", original_error=e,
                context={'file_path': file_path},
            ) from e

    def _register_fingerprints(self, fingerprints: List[Fingerprint],
                               title: str, artist: str, stored_path: str,
                               song_id: Optional[str] = None,
                               meta_json: Optional[str] = None,
                               source: Optional[str] = None,
                               duration: Optional[float] = None) -> str:
        """生成済みフィンガープリントを楽曲として永続化する共通処理

        add_song（ファイル経由）と add_movie（ffmpegパイプ経由）で共有し、
        指紋生成後の検証・メタ整形・DB保存の重複を避ける。
        """
        if song_id is None:
            song_id = str(uuid.uuid4())
        if not fingerprints:
            raise AudioProcessingError(
                "No fingerprints could be generated from audio",
                context={'source': source or stored_path},
            )
        self.logger.info(f"Generated {len(fingerprints)} fingerprints")

        meta_dict = None
        if meta_json:
            try:
                meta_dict = json.loads(meta_json)
            except Exception as e:
                self.logger.warning(f"Failed to parse meta_json: {e}")
        song = Song(
            id=song_id,
            title=title,
            artist=artist,
            file_path=stored_path,
            duration=duration,
            meta=meta_dict if meta_dict else None,
        )

        # backend層はデータ操作失敗時に DatabaseError を送出する契約。
        # add_song は失敗時に例外を送出するためそのまま伝播させる。
        self.database.add_song(song)
        try:
            self.database.add_fingerprints(song_id, fingerprints)
        except DatabaseError:
            # 指紋保存に失敗したら、宙に浮いた楽曲行をロールバックしてから再送出
            try:
                self.database.delete_song(song_id)
            except DatabaseError:
                self.logger.warning(
                    f"Rollback delete_song failed after fingerprint error: {song_id}"
                )
            raise

        self.logger.info(f"Song successfully added: {song_id} - {title} by {artist}")
        return song_id
    
    def search_song(self, query_file_path: str, 
                    min_confidence: float = 0.1,
                    top_k: int = 5) -> List[Dict[str, Any]]:
        """
        音声ファイルでデータベースを検索
        
        指定された音声ファイルからフィンガープリントを生成し、
        データベース内の楽曲と照合して類似楽曲を検索します。
        
        Args:
            query_file_path: 検索対象の音声ファイルパス
            min_confidence: 最小信頼度スコア（0.0-1.0）
            top_k: 返す結果の最大数
            
        Returns:
            List[Dict]: 検索結果のリスト。各辞書には以下のキーが含まれます：
                - song: Song オブジェクト（楽曲情報）
                - confidence: 信頼度スコア（0.0-1.0）
                - match_count: マッチしたフィンガープリント数
                - details: 詳細なマッチング情報
                
        Raises:
            FileNotFoundError: 指定されたファイルが存在しない場合
            MimizamError: 検索処理が予期せず失敗した場合（「一致なし」は空リストで返す）
        """
        try:
            # ファイルの存在確認
            if not os.path.exists(query_file_path):
                raise FileNotFoundError(f"Audio file not found: {query_file_path}")
            
            self.logger.info(f"Starting audio search: {query_file_path}")
            
            # クエリ音声からフィンガープリントを生成
            self.logger.debug("Generating fingerprints for query audio...")
            query_fingerprints = self.fingerprinter.fingerprint_file(query_file_path)
            
            return self._search_fingerprints(
                query_fingerprints, min_confidence, top_k, source=query_file_path,
            )
            
        except (FileNotFoundError, MimizamError):
            # 「一致なし」は空リストで返し、処理失敗は例外として区別する
            raise
        except Exception as e:
            self.logger.error(f"Error occurred during audio search: {e}")
            raise MimizamError(
                "Unexpected error during audio search", original_error=e,
                context={'query_file_path': query_file_path},
            ) from e

    def _search_fingerprints(self, query_fingerprints: List[Fingerprint],
                             min_confidence: float, top_k: int,
                             source: Optional[str] = None) -> List[Dict[str, Any]]:
        """生成済みクエリ指紋でDB検索する共通処理

        search_song（ファイル経由）と search_movie（ffmpegパイプ経由）で共有する。
        指紋が空なら「一致なし」に潰さず処理失敗として例外を送出する。
        """
        if not query_fingerprints:
            raise AudioProcessingError(
                "No fingerprints could be generated from query audio",
                context={'source': source},
            )
        self.logger.info(f"Generated {len(query_fingerprints)} query fingerprints")

        # クエリ全長（=最大 time_offset）。search_movie の映像側 query_duration と
        # 同じく「クエリ指紋の最大タイムスタンプ」を全長として結果に載せ、表示側で
        # 被覆区間バーの基準に使う。
        query_duration = max(
            (fp.time_offset for fp in query_fingerprints), default=0.0
        )

        self.matcher.min_confidence = min_confidence
        self.matcher.max_results = top_k

        matches = self.matcher.find_matches(
            query_fingerprints,
            min_matches=3,
            top_k=top_k,
            include_details=True,
        )

        # find_matches が付与した Song オブジェクトを再利用し、再取得（N+1）を避ける
        results = []
        for match in matches:
            song = match.get('song')
            if song:
                results.append({
                    'song': song,
                    'confidence': match.get('confidence', 0.0),
                    'match_count': match.get('match_count', 0),
                    'query_duration': query_duration,
                    'details': match,
                })

        self.logger.info(f"Retrieved {len(results)} search results")
        return results

    def identify_audio(self, query_file_path: str, 
                      min_confidence: float = 0.3) -> Optional[Tuple[Song, float]]:
        """
        音声ファイルを識別（最も可能性の高い楽曲を1つ返す）
        
        Args:
            query_file_path: 識別対象の音声ファイルパス
            min_confidence: 最小信頼度スコア
            
        Returns:
            Optional[Tuple[Song, float]]: 識別された楽曲と信頼度のタプル。
                                       識別できなかった場合はNone
        """
        results = self.search_song(query_file_path, min_confidence, top_k=1)
        
        if results and results[0]['confidence'] >= min_confidence:
            return (results[0]['song'], results[0]['confidence'])
        return None
    
    def list_songs(self) -> List[Song]:
        """
        データベース内の全楽曲をリスト取得
        
        Returns:
            List[Song]: 楽曲リスト
        """
        return self.database.list_songs()
    
    def get_song(self, song_id: str) -> Optional[Song]:
        """
        指定されたIDの楽曲情報を取得
        
        Args:
            song_id: 楽曲ID
            
        Returns:
            Optional[Song]: 楽曲情報。見つからない場合はNone
        """
        return self.database.get_song(song_id)
    
    def delete_song(self, song_id: str) -> bool:
        """
        楽曲をデータベースから削除
        
        Args:
            song_id: 削除する楽曲のID
            
        Returns:
            bool: 削除に成功した場合True、失敗した場合False
        """
        try:
            result = self.database.delete_song(song_id)
            if result:
                self.logger.info(f"Song deleted: {song_id}")
            else:
                self.logger.warning(f"Failed to delete song: {song_id}")
            return result
        except Exception as e:
            self.logger.error(f"Error occurred during song deletion: {e}")
            return False
    
    def get_database_stats(self) -> Dict[str, int]:
        """
        データベースの統計情報を取得
        
        Returns:
            Dict[str, int]: 統計情報（楽曲数、フィンガープリント数など）
        """
        return self.database.get_database_stats()
    
    # ===== 映像指紋機能 =====

    def _ensure_video_system(self) -> None:
        """映像指紋システムを遅延初期化"""
        if not hasattr(self, '_video_fingerprinter'):
            self._video_fingerprinter = None
        if not hasattr(self, '_video_db'):
            self._video_db = None
        if not hasattr(self, '_video_config'):
            self._video_config = None
        # 生AKAZE記述子のDB保存をユーザが明示設定したか（未設定なら幾何検証の
        # ため add_video 時に既定で保存する）。
        if not hasattr(self, '_video_store_raw_explicit'):
            self._video_store_raw_explicit = False
        # 現在の _video_db を生成した接続パラメータ（後続呼び出しで別パスや別config
        # が渡されたのに使い回してしまう誤接続を防ぐための識別子）。
        if not hasattr(self, '_video_db_key'):
            self._video_db_key = None
        # 映像の方式: "vlad"（V0: VLAD/PCA の候補検索＋RANSAC）か "hash"（時間 3 点ハッシュ）
        if not hasattr(self, '_video_method'):
            self._video_method = "vlad"
        if not hasattr(self, '_video_hasher'):
            self._video_hasher = None

    def configure_video(
        self,
        scene_eval_fps: Optional[float] = None,
        profile_frames: Optional[bool] = None,
        store_raw_descriptors: Optional[bool] = None,
        method: Optional[str] = None,
    ) -> None:
        """映像指紋の実行時設定を行う

        環境変数ではなく VideoFingerprintConfig のフィールドとして
        渡す。VideoFingerprinter 生成前・生成後のどちらでも呼べる。

        Args:
            scene_eval_fps: シーン検出の評価fps（Noneで変更なし）
            profile_frames: 処理時間内訳のログ出力（Noneで変更なし）
            store_raw_descriptors: 生AKAZE記述子をDB保存するか（Noneで変更なし）。
                Trueにすると元映像なしでの指紋再生成
                （rebuild_video_fingerprints）が可能になる。既定はFalseで
                容量肥大を避けるため保存しない。
            method: 映像の方式（Noneで変更なし）。"vlad" は V0（VLAD/PCA の
                候補検索＋RANSAC）、"hash" は時間 3 点ハッシュ。方式ごとに DB の
                中身が違うため、方式を変えたら映像を登録し直す。
        """
        from .video_fingerprinter import VideoFingerprintConfig
        self._ensure_video_system()
        if method is not None:
            if method not in ("vlad", "hash"):
                raise ValueError(f"Unknown video method: {method}")
            self._video_method = method
        if self._video_config is None:
            self._video_config = VideoFingerprintConfig()
        if scene_eval_fps is not None:
            self._video_config.scene_eval_fps = scene_eval_fps
        if profile_frames is not None:
            self._video_config.profile_frames = profile_frames
        if store_raw_descriptors is not None:
            self._video_config.store_raw_descriptors = store_raw_descriptors
            self._video_store_raw_explicit = True
        # 既に生成済みなら即反映（全クラスでconfigを共有）
        vfp = self._video_fingerprinter
        if vfp is not None:
            vfp.config.scene_eval_fps = self._video_config.scene_eval_fps
            vfp.config.profile_frames = self._video_config.profile_frames
            vfp.config.store_raw_descriptors = (
                self._video_config.store_raw_descriptors
            )
            vfp.frame_selector.config = vfp.config
            vfp.encoder.config.scene_eval_fps = vfp.config.scene_eval_fps
            vfp.encoder.config.profile_frames = vfp.config.profile_frames

    def _get_video_fingerprinter(self):
        """映像指紋生成器を取得（遅延インポート）"""
        self._ensure_video_system()
        if self._video_fingerprinter is None:
            from .video_fingerprinter import VideoFingerprinter
            self._video_fingerprinter = VideoFingerprinter(
                config=self._video_config
            )
        return self._video_fingerprinter

    def _get_video_hasher(self):
        """時間 3 点ハッシュの作成器を取得（遅延インポート）"""
        self._ensure_video_system()
        if self._video_hasher is None:
            from .video_hash import VideoHasher
            self._video_hasher = VideoHasher()
        return self._video_hasher

    @staticmethod
    def _read_video_duration(file_path: str) -> float:
        import cv2
        cap = cv2.VideoCapture(file_path)
        duration = cap.get(cv2.CAP_PROP_FRAME_COUNT) / max(
            cap.get(cv2.CAP_PROP_FPS), 1
        )
        cap.release()
        return duration

    def _add_video_hash(
        self, file_path: str, title: str, video_id: str, vdb,
    ) -> str:
        """時間 3 点ハッシュで映像を登録する（元の版＋横に縮めた版）"""
        from .video_hash import detect, read_frames
        hasher = self._get_video_hasher()
        c = hasher.config
        versions = read_frames(
            file_path, c.db_step, c.db_long_side, c.db_stretch
        )
        if not versions[0]:
            raise MimizamError(
                "No frames could be read from the video",
                context={'file_path': file_path},
            )
        raws = [detect(v) for v in versions]
        if not hasher.is_trained:
            self.logger.info("Video hash model not trained: training on this video")
            hasher.train([[r[5] for r in raws[0]]])
        rows = []
        for ver, raw in enumerate(raws):
            for h, ts, anchor, size, angle in hasher.db_rows(
                hasher.select(raw, c.db_static_px)
            ):
                rows.append((h, ver, ts, anchor, size, angle))
        vdb.add_video(Video(
            id=video_id, title=title, file_path=file_path,
            duration=self._read_video_duration(file_path),
            frame_count=len(versions[0]),
        ))
        vdb.add_video_hashes(video_id, rows)
        self.logger.info(
            f"Video successfully added (hash): {video_id} - {title} "
            f"({len(rows)} hashes)"
        )
        return video_id

    def _rank_video_hash(self, query_file_path: str, vdb) -> List[Dict[str, Any]]:
        """時間 3 点ハッシュでクエリを照合し、票の多い順に全候補を返す（判定前）"""
        import numpy as np
        from .video_hash import detect, read_frames, vote
        hasher = self._get_video_hasher()
        c = hasher.config
        images = read_frames(query_file_path, c.query_step, c.query_long_side)[0]
        frames = hasher.select(detect(images), c.query_static_px)
        qh, qf, qa = hasher.query_hashes(frames)
        if not len(qh):
            return []
        rows = vdb.search_video_hashes(np.unique(qh).tolist())
        best = vote(c, frames, qh, qf, qa, rows)
        ranked = sorted(best.items(), key=lambda kv: -kv[1]["votes"])
        videos = vdb.backend.get_videos([vid for vid, _ in ranked])
        qdur = images[-1][0] - images[0][0] + c.query_step if images else 0.0
        out = []
        for i, (vid, b) in enumerate(ranked):
            nxt = ranked[i + 1][1]["votes"] if i + 1 < len(ranked) else 0.0
            margin = b["votes"] - (nxt if i == 0 else ranked[0][1]["votes"])
            out.append({
                "video_id": vid,
                "video": videos.get(vid),
                # 1 位: 2 位との票の差の割合（0〜1）。2 位以下は 0
                "similarity": float(max(margin, 0.0) / b["votes"]) if i == 0 else 0.0,
                "votes": b["votes"],
                "margin": float(margin),
                "is_match": bool(i == 0 and margin > c.margin_threshold),
                "match_details": {
                    "method": "hash",
                    "time_offset": b["offset"],
                    "query_duration": qdur,
                    "regions": [{
                        "db_start": b["offset"],
                        "db_end": b["offset"] + qdur,
                        "frame_count": int(b["votes"]),
                    }],
                },
            })
        return out

    def _get_video_db(
        self,
        db_path: Optional[str] = None,
        config: Optional[DatabaseConfig] = None,
    ):
        """映像指紋DBを取得（遅延インポート、音声と同じバックエンドを使用）

        db_path / config を明示指定した呼び出しが、以前生成した _video_db と別の
        接続先を指す場合は作り直す。キャッシュを無条件に使い回すと、後続で別DBを
        指定しても無視され誤接続する（テストや1プロセス内でのDB切替で顕在化する）。
        いずれも未指定（None）の場合は既存のキャッシュをそのまま使う。
        """
        self._ensure_video_system()

        requested_key = None
        if config is not None:
            # config のいずれかのフィールドが変われば別接続とみなして作り直す。
            # 一部フィールドだけ比較すると password 変更等で誤って旧接続を再利用する。
            requested_key = (
                'config', config.backend, config.host, config.port,
                config.database, config.username, config.password,
                config.file_path, config.index_name,
                config.ca_certs, config.verify_certs,
                config.pool_size, config.pool_timeout,
            )
        elif db_path is not None:
            requested_key = ('path', os.path.abspath(db_path))

        if (self._video_db is not None and requested_key is not None
                and requested_key != self._video_db_key):
            try:
                self._video_db.close()
            except Exception:
                pass
            self._video_db = None

        if self._video_db is None:
            from .video_database import VideoFingerprintDatabase
            self._video_db_key = requested_key
            if config is not None:
                self._video_db = VideoFingerprintDatabase(config=config)
            elif hasattr(self.database, 'config') and self.database.config:
                audio_cfg = self.database.config
                if audio_cfg.backend == 'sqlite':
                    if db_path is None:
                        base_dir = os.path.dirname(
                            audio_cfg.file_path or ""
                        )
                        db_path = os.path.join(
                            base_dir, "video_fingerprints.db"
                        ) if base_dir else "video_fingerprints.db"
                    video_cfg = DatabaseConfig(
                        backend='sqlite', file_path=db_path,
                    )
                else:
                    video_cfg = DatabaseConfig(
                        backend=audio_cfg.backend,
                        host=audio_cfg.host,
                        port=audio_cfg.port,
                        database=audio_cfg.database,
                        username=audio_cfg.username,
                        password=audio_cfg.password,
                        file_path=audio_cfg.file_path,
                        index_name=audio_cfg.index_name,
                        ca_certs=audio_cfg.ca_certs,
                        verify_certs=audio_cfg.verify_certs,
                        pool_size=audio_cfg.pool_size,
                        pool_timeout=audio_cfg.pool_timeout,
                    )
                self._video_db = VideoFingerprintDatabase(config=video_cfg)
            else:
                path = db_path or "video_fingerprints.db"
                self._video_db = VideoFingerprintDatabase(db_path=path)
        return self._video_db

    def add_video(
        self,
        file_path: str,
        title: str,
        video_id: Optional[str] = None,
        video_db_path: Optional[str] = None,
    ) -> Optional[str]:
        """
        映像ファイルをシステムに追加

        映像から指紋を生成し、データベースに保存。
        モデルが未学習の場合は、この映像で学習も行う。

        Args:
            file_path: 映像ファイルのパス
            title: 映像タイトル
            video_id: 映像ID（指定しない場合は自動生成）
            video_db_path: 映像DBファイルパス

        Returns:
            追加に成功した場合は映像ID

        Raises:
            FileNotFoundError: 指定されたファイルが存在しない場合
            MimizamError: 映像指紋の生成失敗など処理が実行できない場合
        """
        try:
            if not os.path.exists(file_path):
                raise FileNotFoundError(
                    f"Video file not found: {file_path}"
                )

            if video_id is None:
                video_id = str(uuid.uuid4())

            self._ensure_video_system()
            if self._video_method == "hash":
                return self._add_video_hash(
                    file_path, title, video_id, self._get_video_db(video_db_path)
                )

            vfp = self._get_video_fingerprinter()
            vdb = self._get_video_db(video_db_path)

            # モデル未学習の場合はこの映像で学習
            if not vfp.is_trained:
                self.logger.info(
                    "Model not trained: training on this video"
                )
                vfp.train_from_videos([file_path])

            # 幾何検証（RANSAC）に使うため、DB側は生AKAZE記述子＋キーポイント座標を
            # 保存する。DBに座標が無いと検索時の幾何検証ができない。既定では保存する
            # が、configure_video(store_raw_descriptors=False) を明示した場合は容量
            # 増加を避けるため保存しない（幾何検証は無効化される）。
            store_raw = (
                vfp.config.store_raw_descriptors
                if self._video_store_raw_explicit else True
            )
            prev_store_raw = vfp.config.store_raw_descriptors
            vfp.config.store_raw_descriptors = store_raw
            try:
                fp = vfp.fingerprint_video(file_path)
            finally:
                vfp.config.store_raw_descriptors = prev_store_raw
            if fp is None:
                # 映像指紋の生成失敗を None に潰さず処理失敗として通知する
                raise MimizamError(
                    "Failed to generate video fingerprint",
                    context={'file_path': file_path},
                )

            # DBに保存
            duration = self._read_video_duration(file_path)

            video = Video(
                id=video_id,
                title=title,
                file_path=file_path,
                duration=duration,
                frame_count=fp.frame_count,
            )
            vdb.add_video(video)
            vdb.add_frame_fingerprints(
                video_id, fp.frame_fingerprints
            )

            # AKAZE記述子を保存（幾何検証・指紋再生成用）。保存失敗は戻り値Falseで
            # 返るため、静かに握り潰さず処理失敗として通知する。
            if store_raw and fp.raw_descriptors:
                if not vdb.add_frame_descriptors(video_id, fp.raw_descriptors):
                    raise MimizamError(
                        "Failed to store frame descriptors",
                        context={'file_path': file_path, 'video_id': video_id},
                    )

            self.logger.info(
                f"Video successfully added: {video_id} - {title}"
            )
            return video_id

        except (FileNotFoundError, MimizamError):
            raise
        except Exception as exc:
            self.logger.error(f"Error occurred while adding video: {exc}")
            raise MimizamError(
                "Unexpected error while adding video", original_error=exc,
                context={'file_path': file_path},
            ) from exc

    @staticmethod
    def _effective_video_score(
        frame_similarity: float,
        match_details: Dict[str, Any],
        votes: int,
        floor: float = 0.2,
    ) -> float:
        """被覆率・票数を反映した実効的な映像スコアを算出する

        frame_similarity（最良フレームのピーク類似度）だけでは、ごく僅かな
        フレームが偶発的に高一致した候補（例: 4/84フレーム）が高評価に
        なってしまう。逆にフレーム数の割合(match_ratio)だけだと、疎なキーフレーム
        でも長く連続一致している真の一致が過小評価される。そこで支配整列が
        クエリ時間軸を連続的にどれだけ覆うか（coverage）とANN得票率を反映する。
        coverage は _compute_match_regions が支配直線インライアの連続被覆から算出
        する（無い場合は従来の match_ratio で代替）。

        strength = 0.5 * 連続被覆率 + 0.5 * 得票率  (いずれも0..1に正規化)
        実効スコア = frame_similarity * (floor + (1 - floor) * strength)
        """
        total = match_details.get("total_frames", 0) or 0
        coverage = match_details.get("coverage")
        if coverage is None:
            coverage = match_details.get("match_ratio", 0.0) or 0.0
        vote_ratio = min(1.0, votes / total) if total > 0 else 0.0
        strength = 0.5 * coverage + 0.5 * vote_ratio
        return frame_similarity * (floor + (1.0 - floor) * strength)

    def _match_and_rank(
        self,
        vdb: 'VideoFingerprintDatabase',
        frame_fingerprints: List[Tuple[int, float, np.ndarray]],
        raw_descriptors: Optional[List[Tuple[int, float, np.ndarray]]],
        top_k: int,
        geom_top_k: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """フレーム指紋から候補を絞り込み、幾何検証して実効スコア順に整列する

        通常（全画面）経路とPiP矩形経路で共通の照合手順:
          1. フレーム指紋のANN近傍投票で候補映像を絞り込む
          2. 候補をフレーム単位の幾何検証（RANSAC）で精密照合する
          3. 被覆率・得票率を反映した実効映像スコアを付与して降順に整列する

        Args:
            vdb: 映像データベース
            frame_fingerprints: クエリのフレーム単位指紋
            raw_descriptors: 幾何検証用のクエリ生記述子（無ければ非幾何にフォールバック）
            top_k: ANN絞り込みの候補数（実際の返却は呼び出し側で切り詰める）
            geom_top_k: クエリフレームごとに幾何照合するDBフレーム数（None で既定）

        Returns:
            実効スコア降順の結果リスト（時間整合区間が無い候補は含まれない）
        """
        _t_ann = time.perf_counter()
        candidates = vdb.search_frame_candidates(
            frame_fingerprints, top_k=top_k * 2
        )
        self.logger.info(
            "[geom-timing] ANN候補絞り込み(得票)=%.3fs, 候補=%d件",
            time.perf_counter() - _t_ann, len(candidates),
        )
        if not candidates:
            return []

        candidate_ids = [c["video_id"] for c in candidates]
        frame_results = vdb.search_video_with_frame_matching(
            frame_fingerprints, candidate_ids, query_raw=raw_descriptors,
            geom_top_k=geom_top_k,
        )

        cand_map = {c["video_id"]: c for c in candidates}
        results: List[Dict[str, Any]] = []
        for fm in frame_results:
            vid = fm["video_id"]
            cand = cand_map.get(vid, {})
            votes = cand.get("votes", 0)
            md = fm.get("match_details", {})
            effective = self._effective_video_score(
                fm["frame_similarity"], md, votes
            )
            entry = {
                "video_id": vid,
                "video_similarity": cand.get("similarity", 0.0),
                "video": cand.get("video"),
                "vote_count": votes,
                "frame_similarity": fm["frame_similarity"],
                # ランキング/統合に使う実効スコアは被覆率・票数を反映
                "similarity": effective,
            }
            if "match_details" in fm:
                entry["match_details"] = fm["match_details"]
            results.append(entry)

        results.sort(key=lambda r: r["similarity"], reverse=True)
        return results

    def search_video(
        self,
        query_file_path: str,
        top_k: int = 5,
        use_frame_matching: bool = True,
        detect_pip: bool = True,
        video_db_path: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        映像ファイルでデータベースを検索

        2段階検索:
          1. フレーム指紋のANN近傍投票で候補映像を絞り込み
          2. フレーム単位指紋で精密照合（時間整合区間を確認）
          3. PiP矩形検出 → 矩形内指紋でDB検索（PiP対策）
        縦横比が 4:3 に近いクエリは、横に戻した版（幅=高さ×16/9）でも 1〜2 を行い、
        幾何照合の枠を広げる（_geom_top_k_narrow）。クエリ側では、キーフレームを
        またいで止まっている点（重ねた文字・ロゴ）を除いてから照合する。

        部分クリップでも該当フレームがANNで直接引けるため、
        25分全編に対する数分クリップの検索でも取りこぼしにくい。

        Args:
            query_file_path: 検索対象の映像ファイルパス
            top_k: 返す結果の最大数
            use_frame_matching: フレーム単位マッチングで精密照合するか
            detect_pip: PiP矩形検出を行うか
            video_db_path: 映像DBファイルパス

        Returns:
            検索結果のリスト（「一致なし」は空リスト）

        Raises:
            FileNotFoundError: 指定されたファイルが存在しない場合
            MimizamError: 未学習・映像指紋生成失敗など処理が実行できない場合
        """
        try:
            if not os.path.exists(query_file_path):
                raise FileNotFoundError(
                    f"Video file not found: {query_file_path}"
                )

            self._ensure_video_system()
            if self._video_method == "hash":
                # 時間 3 点ハッシュ: use_frame_matching・detect_pip は使わない
                # （PiP はハッシュそのもので照合する）。一致は 1 位だけ
                if not self._get_video_hasher().is_trained:
                    raise MimizamError(
                        "Video hash model is not trained. Register a video with add_video() first",
                        context={'query_file_path': query_file_path},
                    )
                ranked = self._rank_video_hash(
                    query_file_path, self._get_video_db(video_db_path)
                )
                return [r for r in ranked if r["is_match"]][:top_k]

            vfp = self._get_video_fingerprinter()
            vdb = self._get_video_db(video_db_path)

            if not vfp.is_trained:
                # 未学習は「一致なし」ではなく前提条件未充足。空リストに潰さず例外化する
                raise MimizamError(
                    "Video model is not trained. Register a video with add_video() first",
                    context={'query_file_path': query_file_path},
                )

            # 幾何検証（RANSAC）のためクエリ側は生AKAZE記述子＋キーポイント座標を
            # 保持する。VLAD/PCAコサインで候補を絞った後、最終判定を幾何整合で行う。
            # 縦横比の狭いクエリは横に戻した版の指紋も作り、両方で検索する。
            prev_store_raw = vfp.config.store_raw_descriptors
            vfp.config.store_raw_descriptors = True
            try:
                fp, stretched_fp, narrow = vfp.fingerprint_query_video(
                    query_file_path
                )
            finally:
                vfp.config.store_raw_descriptors = prev_store_raw
            if fp is None:
                # 映像指紋の生成失敗を「一致なし」に潰さず処理失敗として通知する
                raise MimizamError(
                    "Failed to generate video fingerprint for query",
                    context={'query_file_path': query_file_path},
                )
            # 縦横比の狭いクエリは全経路で幾何照合の枠を広げる
            geom_top_k = vdb._geom_top_k_narrow if narrow else None

            # Step 1+2: ANN近傍投票での候補絞り込み → フレーム単位の幾何検証。
            # 一連は通常経路とPiP経路で共通のため _match_and_rank に集約する。
            if not use_frame_matching:
                _t_ann = time.perf_counter()
                candidates = vdb.search_frame_candidates(
                    fp.frame_fingerprints, top_k=top_k * 2
                )
                self.logger.info(
                    "[geom-timing] ANN候補絞り込み(得票)=%.3fs, 候補=%d件",
                    time.perf_counter() - _t_ann, len(candidates),
                )
                results = candidates[:top_k]
                if stretched_fp is not None:
                    results = self._merge_pip_results(
                        results,
                        vdb.search_frame_candidates(
                            stretched_fp.frame_fingerprints, top_k=top_k * 2
                        ),
                        top_k,
                    )
            else:
                results = self._match_and_rank(
                    vdb, fp.frame_fingerprints, fp.raw_descriptors, top_k,
                    geom_top_k=geom_top_k,
                )[:top_k]
                if stretched_fp is not None:
                    stretched_results = self._match_and_rank(
                        vdb, stretched_fp.frame_fingerprints,
                        stretched_fp.raw_descriptors, top_k,
                        geom_top_k=geom_top_k,
                    )
                    if stretched_results:
                        results = self._merge_pip_results(
                            results, stretched_results, top_k
                        )

            # Step 3: PiP矩形検出 → 矩形内指紋でDB検索
            if detect_pip:
                pip_results = self._search_pip_regions(
                    query_file_path, vfp, vdb, top_k, geom_top_k=geom_top_k,
                )
                if pip_results:
                    results = self._merge_pip_results(
                        results, pip_results, top_k
                    )

            return results

        except (FileNotFoundError, MimizamError):
            raise
        except Exception as exc:
            self.logger.error(f"Error occurred during video search: {exc}")
            raise MimizamError(
                "Unexpected error during video search", original_error=exc,
                context={'query_file_path': query_file_path},
            ) from exc

    def add_movie(
        self,
        file_path: str,
        title: Optional[str] = None,
        artist: str = "Unknown Artist",
        movie_id: Optional[str] = None,
        video_db_path: Optional[str] = None,
        skip_audio: bool = False,
        skip_visual: bool = False,
    ) -> Dict[str, Any]:
        """動画を音声指紋と映像指紋の両方で同一IDで登録する

        search_movie() の登録側。動画から音声を抽出して add_song() で音声
        指紋を、同じ動画で add_video() を呼んで映像指紋を、いずれも同一の
        UUID（song_id / video_id）で登録する。これにより統合検索側は同一IDで
        音声・映像の結果を結合できる。

        Args:
            file_path: 登録対象の動画ファイルパス
            title: タイトル（省略時はファイル名の語幹）
            artist: 音声登録に用いるアーティスト名
            movie_id: 音声・映像に共通で付与するID（省略時は自動生成）
            video_db_path: 映像DBファイルパス
            skip_audio: 音声指紋の登録をスキップする
            skip_visual: 映像指紋の登録をスキップする

        Returns:
            {"id": 付与ID, "title": タイトル,
             "audio_registered": bool, "visual_registered": bool}
        """
        if not os.path.exists(file_path):
            raise FileNotFoundError(
                f"Movie file not found: {file_path}"
            )
        if skip_audio and skip_visual:
            raise ValueError(
                "skip_audio and skip_visual cannot both be set"
            )

        movie_id = movie_id or str(uuid.uuid4())
        title = title or Path(file_path).stem
        audio_registered = False
        visual_registered = False

        if not skip_audio:
            try:
                # ffmpegパイプでPCMを直接読み、一時WAVのI/Oを回避する。
                # 保存する file_path は元の動画パス（旧実装は削除される一時WAVを保存していた）。
                audio = self._decode_audio_from_media(file_path)
                fingerprints = self.fingerprinter.fingerprint_audio(audio)
                # 楽曲長は復号した音声サンプル数／サンプルレートから算出する。
                sr = int(getattr(self.fingerprinter, 'sr', 22050))
                duration = len(audio) / sr if sr > 0 else None
                result_id = self._register_fingerprints(
                    fingerprints, title, artist,
                    stored_path=file_path, song_id=movie_id, source=file_path,
                    duration=duration,
                )
                audio_registered = bool(result_id)
            except Exception as exc:
                self.logger.error(f"Audio fingerprinting error during movie registration: {exc}")

        if not skip_visual:
            try:
                result_id = self.add_video(
                    file_path=file_path,
                    title=title,
                    video_id=movie_id,
                    video_db_path=video_db_path,
                )
                visual_registered = bool(result_id)
            except Exception as exc:
                self.logger.error(f"Video fingerprinting error during movie registration: {exc}")

        return {
            "id": movie_id,
            "title": title,
            "audio_registered": audio_registered,
            "visual_registered": visual_registered,
        }

    def _decode_audio_from_media(self, media_path: str) -> np.ndarray:
        """ffmpegで動画/音声からPCMを取り出し、numpy配列として返す

        一時WAVファイルを書き出さず ffmpeg の標準出力（パイプ）からPCMを直接読み、
        繰り返し運用時のディスクI/Oを削減する。サンプルレートはフィンガープリンタの
        設定（sr）に合わせ、16bitモノラルPCMを [-1, 1) の float32 へ正規化する。
        """
        sr = int(getattr(self.fingerprinter, 'sr', 22050))
        cmd = [
            "ffmpeg", "-nostdin", "-i", media_path,
            "-vn", "-f", "s16le", "-acodec", "pcm_s16le",
            "-ar", str(sr), "-ac", "1",
            "pipe:1",
        ]
        proc = subprocess.run(cmd, capture_output=True, check=True)
        pcm = np.frombuffer(proc.stdout, dtype=np.int16)
        return (pcm.astype(np.float32) / 32768.0)

    @staticmethod
    def _movie_position_diverges(
        audio: Optional[Dict[str, Any]],
        visual: Optional[Dict[str, Any]],
        tolerance: float,
    ) -> bool:
        """同一動画内で音声位置と映像位置が乖離しているか判定する

        音声のDB区間は支配直線 db ≈ time_scale·query + offset の切片 offset
        （=query=0 でのDB位置）とクリップ長から推定し、映像の最大整列区間
        (db_start..db_end)と比較する。両区間の隙間が tolerance を超える場合は
        乖離とみなす。判定に必要なデータが揃わない場合は False（乖離なし扱い＝
        除外しない）。
        """
        if not audio or not visual:
            return False
        offset = audio.get("time_offset")
        md = visual.get("match_details") or {}
        regions = md.get("regions") or []
        if offset is None or not regions:
            return False

        # db = time_scale·query + offset なので、query∈[0, clip_len] のとき
        # DB区間は [offset, offset + time_scale·clip_len]。速度変化を倍率で反映する。
        clip_len = md.get("query_duration", 0.0) or 0.0
        time_scale = audio.get("time_scale", 1.0) or 1.0
        audio_db_start = offset
        audio_db_end = offset + time_scale * clip_len
        a_lo = min(audio_db_start, audio_db_end)
        a_hi = max(audio_db_start, audio_db_end)

        # 映像はフレーム数最多の整列区間を代表とする
        region = max(regions, key=lambda r: r.get("frame_count", 0))
        v_lo = region.get("db_start", 0.0)
        v_hi = region.get("db_end", 0.0)

        # 区間同士の隙間（重なれば0）
        gap = max(0.0, v_lo - a_hi, a_lo - v_hi)
        return gap > tolerance

    def _merge_movie_results(
        self,
        audio_results: List[Dict[str, Any]],
        visual_results: List[Dict[str, Any]],
        divergence_tolerance: float,
    ) -> List[Dict[str, Any]]:
        """音声検索と映像検索の結果をIDで結合し統合スコアを算出する

        同一UUIDで登録されている場合、song_id と video_id が一致する。
        両方一致（かつ位置が乖離しない）なら幾何平均で持ち上げ、片方のみ
        または位置乖離ありなら高い方のモダリティを 0.8 掛けで評価する。

        統合スコアの式:
            両モダリティ一致・非乖離: √(音声信頼度 × 実効映像スコア)
            片方のみ / 位置乖離あり:   max(音声信頼度, 実効映像スコア) × 0.8
        """
        audio_map: Dict[str, Dict[str, Any]] = {}
        for match in audio_results:
            song = match.get("song")
            if song is not None:
                sid = song.id if hasattr(song, "id") else str(song)
                audio_map[sid] = match

        visual_map: Dict[str, Dict[str, Any]] = {}
        for result in visual_results:
            visual_map[result.get("video_id", "")] = result

        merged: List[Dict[str, Any]] = []
        for item_id in set(audio_map) | set(visual_map):
            audio = audio_map.get(item_id)
            visual = visual_map.get(item_id)

            a_score = 0.0
            v_score = 0.0
            entry: Dict[str, Any] = {"id": item_id}

            if audio:
                a_score = audio.get("confidence", 0.0)
                entry["audio_confidence"] = a_score
                entry["audio_match"] = audio

            if visual:
                v_score = visual.get("similarity", 0.0)
                entry["visual_similarity"] = v_score
                entry["visual_match"] = visual

            diverged = self._movie_position_diverges(
                audio, visual, divergence_tolerance
            )
            entry["position_diverged"] = diverged

            if a_score > 0 and v_score > 0 and not diverged:
                entry["combined_score"] = math.sqrt(a_score * v_score)
            else:
                entry["combined_score"] = max(a_score, v_score) * 0.8

            song = audio.get("song") if audio else None
            video = visual.get("video") if visual else None
            entry["title"] = (
                getattr(song, "title", None)
                or getattr(video, "title", None)
            )
            entry["file_path"] = (
                getattr(video, "file_path", None)
                or getattr(song, "file_path", None)
            )

            merged.append(entry)

        merged.sort(key=lambda x: x["combined_score"], reverse=True)
        return merged

    def search_movie(
        self,
        query_file_path: str,
        top_k: int = 5,
        use_frame_matching: bool = True,
        detect_pip: bool = False,
        video_db_path: Optional[str] = None,
        skip_audio: bool = False,
        skip_visual: bool = False,
        divergence_tolerance: float = 30.0,
        min_combined_score: float = 0.0,
        min_audio_confidence: float = 0.0,
    ) -> List[Dict[str, Any]]:
        """動画を音声指紋と映像指紋の両方で検索し、結果を統合する

        動画から音声を抽出して音声検索し、同じ動画で映像検索した結果を
        同一UUID（song_id / video_id）で結合する。両モダリティが一致し
        位置が乖離しなければ幾何平均で持ち上げ、片方のみ・位置乖離ありなら
        高い方のモダリティを 0.8 掛けで評価する（統合スコアの詳細は
        docs/video_fingerprint_spec.md 3.3 の実効映像スコアも参照）。

        Args:
            query_file_path: 検索対象の動画ファイルパス
            top_k: 返す結果の最大数
            use_frame_matching: 映像でフレーム単位精密照合を行うか
            detect_pip: PiP矩形検出を行うか
            video_db_path: 映像DBファイルパス
            skip_audio: 音声検索をスキップする
            skip_visual: 映像検索をスキップする
            divergence_tolerance: 音声DB区間と映像DB区間の乖離許容（秒）
            min_combined_score: これ未満の統合スコアを除外する閾値
            min_audio_confidence: 統合前に音声候補を足切りする信頼度の閾値。
                これ未満の音声候補は統合に使わない（映像の結果は残る）

        Returns:
            統合検索結果のリスト（combined_score 降順）。各要素は id / title /
            file_path / combined_score / position_diverged を持ち、該当時に
            audio_confidence / audio_match / visual_similarity / visual_match を含む。
        """
        if not os.path.exists(query_file_path):
            raise FileNotFoundError(
                f"Movie file not found: {query_file_path}"
            )

        audio_results: List[Dict[str, Any]] = []
        visual_results: List[Dict[str, Any]] = []
        # 実行したモダリティが「すべて例外で失敗」した場合を「一致なし（空結果）」
        # と取り違えないよう、失敗を記録して両方失敗時はエラーとして通知する。
        attempted = 0
        audio_error: Optional[Exception] = None
        visual_error: Optional[Exception] = None

        if not skip_audio:
            attempted += 1
            try:
                # ffmpegパイプでPCMを直接読み、一時WAVのI/Oを回避する
                audio = self._decode_audio_from_media(query_file_path)
                query_fingerprints = self.fingerprinter.fingerprint_audio(audio)
                raw_matches = self._search_fingerprints(
                    query_fingerprints, min_confidence=min_audio_confidence,
                    top_k=top_k * 4,
                    source=query_file_path,
                )
                for match in raw_matches:
                    details = match.get("details", {})
                    audio_results.append({
                        "song": match["song"],
                        "confidence": match["confidence"],
                        "match_count": match.get("match_count", 0),
                        "time_offset": details.get("time_offset", 0),
                        "time_scale": details.get("time_scale", 1.0),
                        "freq_scale": details.get("freq_scale", 1.0),
                        "detailed_info": details.get("detailed_info"),
                    })
            except Exception as exc:
                audio_error = exc
                self.logger.warning(f"Audio search error during movie search: {exc}")

        if not skip_visual:
            attempted += 1
            try:
                visual_results = self.search_video(
                    query_file_path=query_file_path,
                    top_k=top_k * 4,
                    use_frame_matching=use_frame_matching,
                    detect_pip=detect_pip,
                    video_db_path=video_db_path,
                )
            except Exception as exc:
                visual_error = exc
                self.logger.warning(f"Video search error during movie search: {exc}")

        # 実行したモダリティが1つ以上あり、そのすべてが例外で失敗した場合は、
        # 空の結果（＝一致なし）に潰さず処理失敗として通知する。
        errors = [e for e in (audio_error, visual_error) if e is not None]
        if attempted > 0 and len(errors) == attempted:
            raise MimizamError(
                "Movie search failed for all attempted modalities",
                original_error=errors[0],
                context={
                    'file_path': query_file_path,
                    'skip_audio': skip_audio,
                    'skip_visual': skip_visual,
                },
            )

        merged = self._merge_movie_results(
            audio_results, visual_results, divergence_tolerance
        )
        if min_combined_score > 0.0:
            merged = [
                m for m in merged
                if m["combined_score"] >= min_combined_score
            ]
        return merged[:top_k]

    def _search_pip_regions(
        self, query_path, vfp, vdb, top_k, geom_top_k=None,
    ) -> List[Dict[str, Any]]:
        """PiP矩形内の指紋でDB検索する

        矩形内指紋も通常経路と同じ _match_and_rank（ANN絞り込み→フレーム単位の
        幾何検証→実効スコア化）に通す。これにより PiP 結果も match_details（区間）と
        実効スコアを持ち、通常経路の結果と同じ尺度で統合・順位付けできる。
        幾何検証にはクエリ側の生記述子が要るため、指紋生成の間だけ
        store_raw_descriptors を有効化する（通常経路の search_video と同型）。
        """
        try:
            prev_store_raw = vfp.config.store_raw_descriptors
            vfp.config.store_raw_descriptors = True
            try:
                pip_fps = vfp.fingerprint_pip_regions(query_path)
            finally:
                vfp.config.store_raw_descriptors = prev_store_raw
            if not pip_fps:
                return []

            pip_results: List[Dict[str, Any]] = []
            for region, pip_fp in pip_fps:
                region_info = {
                    "x": region.x, "y": region.y,
                    "w": region.w, "h": region.h,
                    "pip_score": region.pip_score,
                }
                entries = self._match_and_rank(
                    vdb, pip_fp.frame_fingerprints,
                    getattr(pip_fp, "raw_descriptors", None), top_k,
                    geom_top_k=geom_top_k,
                )
                for e in entries:
                    # どのPiP矩形由来の一致かを保持する（表示・デバッグ用）
                    e["pip_region"] = region_info
                pip_results.extend(entries)

            return pip_results
        except Exception as exc:
            self.logger.warning(f"PiP search error: {exc}")
            return []

    @staticmethod
    def _merge_pip_results(
        base_results, pip_results, top_k
    ) -> List[Dict[str, Any]]:
        """通常検索結果とPiP検索結果を実効スコア基準で統合する

        両経路とも同じ実効スコア（similarity）と match_details を持つため、
        video_id ごとに実効スコアが高い方を採用する。PiP側が勝った場合は
        その pip_region（一致した矩形）も引き継ぐ。
        """
        by_id: Dict[str, Dict[str, Any]] = {}
        for r in base_results:
            by_id[r["video_id"]] = r

        for pr in pip_results:
            vid = pr["video_id"]
            cur = by_id.get(vid)
            if cur is None or pr.get("similarity", 0) > cur.get(
                "similarity", 0
            ):
                by_id[vid] = pr

        merged = list(by_id.values())
        merged.sort(
            key=lambda r: r.get("similarity", 0), reverse=True
        )
        return merged[:top_k]

    def train_video_model(
        self,
        video_paths: List[str],
        model_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        複数映像から映像指紋モデルを学習

        Args:
            video_paths: 学習用映像ファイルパスのリスト
            model_path: モデル保存先パス（オプション）

        Returns:
            学習統計情報
        """
        self._ensure_video_system()
        if self._video_method == "hash":
            from .video_hash import detect, read_frames
            hasher = self._get_video_hasher()
            c = hasher.config
            descs = [[r[5] for r in detect(read_frames(path, c.db_step, c.db_long_side)[0])]
                     for path in video_paths]
            hasher.train(descs)
            if model_path:
                hasher.save(model_path)
            return {"videos": len(video_paths),
                    "frames": int(sum(len(v) for v in descs))}
        vfp = self._get_video_fingerprinter()
        stats = vfp.train_from_videos(video_paths)
        if model_path:
            vfp.save_model(model_path)
        return stats

    def load_video_model(self, model_path: str) -> None:
        """
        保存済み映像指紋モデルを読み込み（npz形式のみ対応）

        Args:
            model_path: モデルファイルパス
        """
        self._ensure_video_system()
        if self._video_method == "hash":
            self._get_video_hasher().load(model_path)
            return
        vfp = self._get_video_fingerprinter()
        vfp.load_model(model_path)

    def rebuild_video_fingerprints(
        self,
        video_db_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        DB内の全映像指紋を保存済み記述子から再生成

        モデル更新後に元映像なしで指紋を再計算する。
        事前にload_video_model()で新モデルを読み込んでおくこと。

        Args:
            video_db_path: 映像DBファイルパス

        Returns:
            再生成統計: {"total": 件数, "success": 成功数, "skip": スキップ数}
        """
        self._ensure_video_system()
        if self._video_method == "hash":
            raise MimizamError(
                "rebuild_video_fingerprints is not supported with the hash "
                "method. Register the videos again"
            )
        vfp = self._get_video_fingerprinter()
        vdb = self._get_video_db(video_db_path)

        if not vfp.is_trained:
            raise RuntimeError(
                "Model is not trained. "
                "Call load_video_model() first"
            )

        all_desc = vdb.get_all_frame_descriptors()

        # 記述子が1件も保存されていない場合、再生成は無言で全スキップに
        # 落ちるだけで実質機能しない。store_raw_descriptors(既定False)を
        # 有効化して登録し直す必要があることを明確なエラーで知らせる。
        if not any(descs for descs in all_desc.values()):
            raise RuntimeError(
                "No raw descriptors are stored in the database for "
                "rebuilding. Fingerprint rebuilding requires descriptor "
                "retention at registration time. Set "
                "configure_video(store_raw_descriptors=True) and register "
                "again."
            )

        stats = {"total": len(all_desc), "success": 0, "skip": 0}

        for vid_id, frame_descs in all_desc.items():
            if not frame_descs:
                stats["skip"] += 1
                self.logger.warning(
                    f"No descriptors (skipped): {vid_id}"
                )
                continue

            fp = vfp.rebuild_from_descriptors(frame_descs)
            if fp is None:
                stats["skip"] += 1
                continue

            vdb.add_frame_fingerprints(
                vid_id, fp.frame_fingerprints
            )
            stats["success"] += 1
            self.logger.info(
                f"Fingerprint rebuilt: {vid_id} "
                f"({fp.frame_count} frames)"
            )

        self.logger.info(
            f"Fingerprint rebuild complete: "
            f"{stats['success']}/{stats['total']} succeeded"
        )
        return stats

    def get_video_database_stats(
        self, video_db_path: Optional[str] = None
    ) -> Dict[str, int]:
        """映像指紋DBの統計情報を取得"""
        vdb = self._get_video_db(video_db_path)
        return vdb.get_stats()

    def close(self) -> None:
        """
        Mimizamシステムを終了（データベース接続を閉じる）
        """
        if hasattr(self, 'database') and self.database:
            self.database.disconnect()
        if hasattr(self, '_video_db') and self._video_db:
            self._video_db.close()
            self._video_db = None
        self.logger.info("Mimizam system terminated")
    
    def __enter__(self):
        """コンテキストマネージャーのエントリ"""
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """コンテキストマネージャーの終了"""
        self.close()
    
    def __del__(self):
        """デストラクタ"""
        self.close()

# 以下、各種バックエンド用のユーティリティ関数

def create_mimizam_sqlite(db_path: str = "mimizam.db", 
                         matcher_config: Optional[Dict[str, Any]] = None,
                         **fingerprinter_config) -> Mimizam:
    """
    SQLiteバックエンドを使用するMimizamインスタンスを簡単に作成
    
    Args:
        db_path: SQLiteデータベースファイルのパス
        matcher_config: FingerprintMatcherの設定パラメータ
        **fingerprinter_config: AudioFingerprinterの設定パラメータ
        
    Returns:
        Mimizam: 設定済みのMimizamインスタンス
    """
    config = DatabaseConfig(
        backend='sqlite',
        file_path=db_path
    )
    return Mimizam(config, fingerprinter_config, matcher_config)


def create_mimizam_mysql(host: str, port: int, database: str, 
                        username: str, password: str, 
                        matcher_config: Optional[Dict[str, Any]] = None,
                        **fingerprinter_config) -> Mimizam:
    """
    MySQLバックエンドを使用するMimizamインスタンスを簡単に作成
    
    Args:
        host: MySQLサーバーのホスト
        port: MySQLサーバーのポート
        database: データベース名
        username: ユーザー名
        password: パスワード
        matcher_config: FingerprintMatcherの設定パラメータ
        **fingerprinter_config: AudioFingerprinterの設定パラメータ
        
    Returns:
        Mimizam: 設定済みのMimizamインスタンス
    """
    config = DatabaseConfig(
        backend='mysql',
        host=host,
        port=port,
        database=database,
        username=username,
        password=password
    )
    return Mimizam(config, fingerprinter_config, matcher_config)


def create_mimizam_mariadb(host: str, port: int, database: str,
                           username: str, password: str,
                           matcher_config: Optional[Dict[str, Any]] = None,
                           **fingerprinter_config) -> Mimizam:
    """
    MariaDBバックエンドを使用するMimizamインスタンスを簡単に作成

    MariaDB 11.7+ ではフレーム指紋検索にネイティブベクトルANN
    （VECTOR型 + VECTOR INDEX + VEC_DISTANCE_COSINE）が用いられる。

    Args:
        host: MariaDBサーバーのホスト
        port: MariaDBサーバーのポート
        database: データベース名
        username: ユーザー名
        password: パスワード
        matcher_config: FingerprintMatcherの設定パラメータ
        **fingerprinter_config: AudioFingerprinterの設定パラメータ

    Returns:
        Mimizam: 設定済みのMimizamインスタンス
    """
    config = DatabaseConfig(
        backend='mariadb',
        host=host,
        port=port,
        database=database,
        username=username,
        password=password
    )
    return Mimizam(config, fingerprinter_config, matcher_config)


def create_mimizam_postgresql(host: str, port: int, database: str, 
                             username: str, password: str, 
                             matcher_config: Optional[Dict[str, Any]] = None,
                             **fingerprinter_config) -> Mimizam:
    """
    PostgreSQLバックエンドを使用するMimizamインスタンスを簡単に作成
    
    Args:
        host: PostgreSQLサーバーのホスト
        port: PostgreSQLサーバーのポート
        database: データベース名
        username: ユーザー名
        password: パスワード
        matcher_config: FingerprintMatcherの設定パラメータ
        **fingerprinter_config: AudioFingerprinterの設定パラメータ
        
    Returns:
        Mimizam: 設定済みのMimizamインスタンス
    """
    config = DatabaseConfig(
        backend='postgresql',
        host=host,
        port=port,
        database=database,
        username=username,
        password=password
    )
    return Mimizam(config, fingerprinter_config, matcher_config)


def create_mimizam_elasticsearch(host: str, port: int, 
                                index_name: str = "mimizam_songs",
                                matcher_config: Optional[Dict[str, Any]] = None,
                                **fingerprinter_config) -> Mimizam:
    """
    Elasticsearchバックエンドを使用するMimizamインスタンスを簡単に作成
    
    Args:
        host: Elasticsearchサーバーのホスト
        port: Elasticsearchサーバーのポート
        index_name: インデックス名
        matcher_config: FingerprintMatcherの設定パラメータ
        **fingerprinter_config: AudioFingerprinterの設定パラメータ
        
    Returns:
        Mimizam: 設定済みのMimizamインスタンス
    """
    config = DatabaseConfig(
        backend='elasticsearch',
        host=host,
        port=port,
        index_name=index_name,
        verify_certs=False
    )
    return Mimizam(config, fingerprinter_config, matcher_config)
