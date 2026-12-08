# -*- coding: utf-8 -*-
"""酷我音乐 PC 客户端云同步协议封装。

协议来源：PC 客户端 9.x 的 KwModNewCloudSync.dll
接口基址：http://nplserver.kuwo.cn/pl.svc

注意：这是非公开接口，登录态（uid/sid）来自本机客户端配置，
客户端重新登录后 sid 会变化，需要重新读取。
"""

from __future__ import annotations

import contextlib
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

import requests

API_URL = "http://nplserver.kuwo.cn/pl.svc"
CONFIG_PATH = (
    Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    / "kuwodata"
    / "kwmusic2013"
    / "Conf"
    / "User"
    / "config.ini"
)

ERROR_HINTS = {
    602: "登录态失效：请在酷我 PC 客户端确认已登录，然后点“切换登录态”",
    603: "参数错误：请检查歌单名是否为空或过长",
    607: "歌单不存在，可能已经被删除",
    609: "同名歌单已存在，请换一个名字",
}

AUDIO_QUALITIES = [
    {"key": "128kmp3", "label": "标准 128K（MP3/AAC）", "short": "标准 128K"},
    {"key": "320kmp3", "label": "高品 MP3 320K", "short": "高品 320K"},
    {"key": "2000kflac", "label": "无损 FLAC", "short": "无损 FLAC"},
    {"key": "4000kflac", "label": "Hi-Res FLAC", "short": "Hi-Res FLAC"},
]

MV_QUALITIES = [
    {"key": "MP4L", "label": "320P", "height": 320, "kbps": 256},
    {"key": "MP4", "label": "480P", "height": 480, "kbps": 512},
    {"key": "MP4HV", "label": "480P 高码率", "height": 480, "kbps": 1000},
    {"key": "MP4UL", "label": "720P", "height": 720, "kbps": 2000},
    {"key": "MP4BD", "label": "1080P", "height": 1080, "kbps": 3000},
]

MV_RANK = {"MP4L": 1, "MP4": 2, "MP4HV": 3, "MP4UL": 4, "MP4BD": 5}
MV_LABEL_RANK = {item["label"]: MV_RANK[item["key"]] for item in MV_QUALITIES}
MV_FILE_RE = re.compile(r"^(?P<base>.+) \[MV (?P<label>[^\]]+)\]\.mp4$", re.IGNORECASE)
MV_BACKUP_DIR = "_低清晰度备份"


def scan_mv_files(root: Path) -> dict[str, list[dict]]:
    """按“歌手 - 歌名”聚合目录中的 MV 文件。"""
    index: dict[str, list[dict]] = {}
    for path in Path(root).glob("*.mp4"):
        m = MV_FILE_RE.match(path.name)
        if not m:
            continue
        rank = MV_LABEL_RANK.get(m.group("label"))
        if rank is None:
            continue
        index.setdefault(m.group("base"), []).append(
            {"path": path, "rank": rank, "label": m.group("label")}
        )
    return index


def move_mv_to_backup(path: Path, backup_dir: Path) -> Path:
    """把低清晰度文件移到备份目录，不直接删除。"""
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / path.name
    n = 2
    while dest.exists():
        dest = backup_dir / f"{path.stem} ({n}){path.suffix}"
        n += 1
    path.replace(dest)
    return dest


def dedupe_mv_dir(root: Path, progress: Optional[Callable[[dict], None]] = None) -> int:
    """同名歌曲只保留最高清晰度，低清晰度文件移到 _低清晰度备份，返回移动数量。"""
    root = Path(root)
    backup_dir = root / MV_BACKUP_DIR
    moved = 0
    for base, entries in scan_mv_files(root).items():
        if len(entries) <= 1:
            continue
        entries.sort(key=lambda e: e["rank"], reverse=True)
        keep = entries[0]
        for entry in entries[1:]:
            try:
                dest = move_mv_to_backup(entry["path"], backup_dir)
                moved += 1
                if progress:
                    progress(
                        {
                            "event": "log",
                            "message": f"清理低清晰度：{entry['path'].name}（保留 {keep['path'].name}）→ {MV_BACKUP_DIR}/",
                        }
                    )
            except Exception as exc:
                if progress:
                    progress(
                        {
                            "event": "log",
                            "message": f"清理失败：{entry['path'].name}：{exc}",
                        }
                    )
    return moved


class RangeNotSupported(Exception):
    pass

MV_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 19_4 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.4 Mobile/15E148 Safari/604.1"
)


class DownloadCancelled(Exception):
    pass


class KwApiError(RuntimeError):
    def __init__(self, code: int, reason: str):
        self.code = code
        self.reason = reason
        hint = ERROR_HINTS.get(code)
        super().__init__(f"[{code}] {reason}" + (f"（{hint}）" if hint else ""))


@dataclass
class Session:
    uid: str
    sid: str
    prod: str = "MUSIC_9.6.0.0_UG1"

    @property
    def masked_sid(self) -> str:
        return mask_sid(self.sid)


def mask_sid(sid: str) -> str:
    sid = str(sid or "")
    if len(sid) <= 4:
        return "****"
    return f"{sid[:2]}****{sid[-2:]}"


def load_session(config_path: Path = CONFIG_PATH) -> Session:
    """从客户端 config.ini 读取登录态（GB18030 编码）。"""
    if not Path(config_path).exists():
        raise KwApiError(-1, f"未找到客户端配置文件：{config_path}")

    text = Path(config_path).read_bytes().decode("gb18030", errors="ignore")
    uid = re.search(r"(?m)^NetID=(\d+)", text)
    sid = re.search(r"(?m)^SessonID=(\d+)", text)
    ver = re.search(r"(?m)^version=(MUSIC_[^\s]+)", text)
    if not uid or not sid:
        raise KwApiError(-1, "配置文件里没有 NetID / SessonID，请先在客户端登录")

    return Session(
        uid=uid.group(1),
        sid=sid.group(1),
        prod=ver.group(1) if ver else "MUSIC_9.6.0.0_UG1",
    )


def classify_song_name(name: str) -> str:
    """按歌名归类：cn=中文，en=英文，other=其他。"""
    name = name or ""
    if re.search(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]", name):
        return "cn"
    if re.search(r"[\u3040-\u30FF\u31F0-\u31FF\uAC00-\uD7AF\u1100-\u11FF]", name):
        return "other"
    if re.search(r"[A-Za-z]", name):
        return "en"
    return "other"


class KwClient:
    def __init__(self, session: Optional[Session] = None, timeout: int = 30):
        self.session = session or load_session()
        self.timeout = timeout
        self.http = requests.Session()
        self.http.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
                )
            }
        )

    # ---------- 基础请求 ----------
    def _call(
        self,
        op: str,
        params: Optional[dict] = None,
        body: Optional[dict] = None,
        timeout: Optional[int] = None,
    ) -> dict:
        query = {
            "op": op,
            "encode": "utf-8",
            "plat": "pc",
            "corp": "kuwo",
            "uid": self.session.uid,
            "sid": self.session.sid,
            "devid": 0,
            "prod": self.session.prod,
            "ttime": int(time.time()),
            "source": "pc",
        }
        if params:
            query.update(params)

        last_err: Optional[Exception] = None
        for attempt in range(3):
            try:
                if body is None:
                    resp = self.http.get(API_URL, params=query, timeout=timeout or self.timeout)
                else:
                    resp = self.http.post(
                        API_URL,
                        params=query,
                        json=body,
                        timeout=timeout or self.timeout,
                    )
                resp.raise_for_status()
                data = resp.json()
                code = int(data.get("errcode", 0))
                if code != 0:
                    raise KwApiError(code, str(data.get("reason") or "unknown error"))
                return data
            except KwApiError:
                raise
            except (requests.RequestException, ValueError) as exc:
                last_err = exc
                if attempt < 2:
                    time.sleep(1.5)
                    continue
                raise KwApiError(-1, f"网络请求失败：{exc}") from exc

        raise KwApiError(-1, f"网络请求失败：{last_err}")

    # ---------- 查询 ----------
    def list_playlists(self, show_empty: bool = False) -> list[dict]:
        data = self._call("pl3_getuserlists")
        items = []
        for p in data.get("plist", []):
            title = (p.get("title") or "").strip()
            hidden = int(p.get("hidden") or 0)
            if not show_empty and (not title or hidden == 1):
                continue
            items.append(
                {
                    "id": int(p.get("id") or 0),
                    "title": title,
                    "musicnum": int(p.get("musicnum") or 0),
                    "ispub": bool(p.get("ispub")),
                    "type": p.get("type") or "",
                    "hidden": hidden,
                    "raw": p,
                }
            )
        return items

    def get_playlist(self, pid: int) -> dict:
        data = self._call(
            "pl3_getlist",
            params={"pid": int(pid), "sig": 0},
            timeout=90,
        )
        info = data.get("info") or {}
        songs = []
        for s in info.get("musiclist") or []:
            sid = s.get("id")
            if sid is None:
                continue
            mv_id = 0
            mvp = s.get("mvpayinfo")
            if isinstance(mvp, dict):
                try:
                    mv_id = int(mvp.get("vid") or 0)
                except (TypeError, ValueError):
                    mv_id = 0
            if not mv_id:
                for key in ("mvid", "mkvrid"):
                    try:
                        mv_id = int(s.get(key) or 0)
                    except (TypeError, ValueError):
                        mv_id = 0
                    if mv_id:
                        break
            songs.append(
                {
                    "id": int(sid),
                    "name": s.get("name") or "",
                    "artist": s.get("artist") or "",
                    "album": s.get("album") or "",
                    "duration": s.get("duration") or "",
                    "hasmv": bool(int(s.get("hasmv") or 0)) or mv_id > 0,
                    "mv_id": mv_id,
                }
            )
        return {
            "id": int(info.get("id") or pid),
            "title": info.get("title") or "",
            "musicnum": int(info.get("musicnum") or len(songs)),
            "ispub": bool(info.get("ispub")),
            "songs": songs,
            "raw": info,
        }

    # ---------- 写入 ----------
    def create_playlist(self, title: str, private: bool = True) -> int:
        title = (title or "").strip()
        if not title:
            raise KwApiError(603, "歌单名不能为空")
        if len(title) > 40:
            raise KwApiError(603, "歌单名不能超过 40 个字符")
        body = {
            "ispub": not private,
            "turn": 0,
            "title": title,
            "tag": "",
            "pic": "",
            "intro": "",
        }
        data = self._call("pl3_addlist", body=body)
        return int(data.get("pid") or 0)

    def add_songs(self, pid: int, song_ids: Iterable[int], pos: int = 0) -> None:
        ids = [int(x) for x in song_ids]
        if not ids:
            return
        # 新建歌单后服务端有短暂延迟，刚创建就加歌可能返回 607，重试几次
        for attempt in range(6):
            try:
                self._call(
                    "pl3_add",
                    body={"data": ids, "pid": int(pid), "pos": int(pos)},
                )
                return
            except KwApiError as exc:
                if exc.code == 607 and attempt < 5:
                    time.sleep(1.0)
                    continue
                raise

    def delete_playlists(self, pids: Iterable[int]) -> None:
        ids = [int(x) for x in pids]
        if not ids:
            return
        self._call("pl3_deletelist", body={"plist": ids})

    def remove_songs(self, pid: int, song_ids: Iterable[int]) -> None:
        """从歌单中移除歌曲（不删除歌曲文件）。"""
        ids = [int(x) for x in song_ids]
        if not ids:
            return
        for attempt in range(6):
            try:
                self._call(
                    "pl3_delete",
                    body={"data": ids, "pid": int(pid)},
                )
                return
            except KwApiError as exc:
                if exc.code == 607 and attempt < 5:
                    time.sleep(1.0)
                    continue
                raise

    def move_songs(
        self,
        source_pid: int,
        target_pid: int,
        song_ids: Iterable[int],
        batch_size: int = 100,
        progress: Optional[Callable[[str], None]] = None,
    ) -> dict:
        """移动歌曲：先写入目标并校验，再从源歌单移除。

        先写后删，任何一步失败都不会丢歌；目标校验失败时不会动源歌单。
        """
        def emit(msg: str) -> None:
            if progress:
                progress(msg)

        ids = []
        seen = set()
        for x in song_ids:
            x = int(x)
            if x not in seen:
                seen.add(x)
                ids.append(x)
        if not ids:
            return {"moved": 0}
        if int(source_pid) == int(target_pid):
            raise KwApiError(603, "源歌单和目标歌单不能相同")

        emit("读取目标歌单...")
        target = self.get_playlist(target_pid)
        target_ids = {s["id"] for s in target["songs"]}
        to_add = [x for x in ids if x not in target_ids]
        if to_add:
            emit(f"写入目标歌单（{len(to_add)} 首）...")
            self.add_songs_batched(
                target_pid,
                to_add,
                batch_size=batch_size,
                reverse_batches=True,
                progress=emit,
            )

        emit("校验目标歌单...")
        time.sleep(1.0)
        target_after = self.get_playlist(target_pid)
        target_after_ids = {s["id"] for s in target_after["songs"]}
        missing = [x for x in ids if x not in target_after_ids]
        if missing:
            raise KwApiError(
                -1, f"目标歌单校验失败，缺少 {len(missing)} 首；未从源歌单移除"
            )

        emit("从源歌单移除...")
        chunks = [ids[i : i + batch_size] for i in range(0, len(ids), batch_size)]
        for idx, chunk in enumerate(chunks):
            self.remove_songs(source_pid, chunk)
            emit(f"从源歌单移除第 {idx + 1}/{len(chunks)} 批（{len(chunk)} 首）")
            time.sleep(0.25)

        emit("校验源歌单...")
        time.sleep(1.0)
        source_after = self.get_playlist(source_pid)
        source_after_ids = {s["id"] for s in source_after["songs"]}
        still = [x for x in ids if x in source_after_ids]
        if still:
            raise KwApiError(
                -1, f"已写入目标歌单，但源歌单仍有 {len(still)} 首未移除"
            )

        return {
            "moved": len(ids),
            "added_to_target": len(to_add),
            "source_remaining": len(source_after["songs"]),
            "target_count": len(target_after["songs"]),
        }

    # ---------- 下载 ----------
    def _resolve_audio_key(self, rid: int, key: str) -> Optional[dict]:
        params = {
            "f": "web",
            "source": "kwplayercar_ar_6.0.0.9_B_jiakong_vh.apk",
            "from": "PC",
            "type": "convert_url_with_sign",
            "br": key,
            "rid": str(rid),
            "user": f"C_APK_guanwang_{int(time.time() * 1000)}{os.urandom(3).hex()}",
        }
        try:
            resp = self.http.get(
                "https://mobi.kuwo.cn/mobi.s", params=params, timeout=30
            )
            resp.raise_for_status()
            data = resp.json().get("data") or {}
            url = (data.get("url") or "").strip()
            fmt = (data.get("format") or "").lower()
            bitrate = int(data.get("bitrate") or 0)
            if not url or fmt not in {"mp3", "flac", "aac", "m4a", "ogg", "wav"}:
                return None
            return {
                "url": url,
                "format": fmt,
                "bitrate": bitrate,
                "label": self.audio_quality_label(fmt, bitrate),
                "requested": key,
            }
        except Exception:
            return None

    def resolve_audio_urls(self, rid: int, quality_keys: Iterable[str]) -> list[dict]:
        keys = list(quality_keys)
        if "auto" in keys:
            # 自动最高：优先 Hi-Res FLAC，其次无损 FLAC、320K、最低档
            for key, minimum in [
                ("4000kflac", 4000),
                ("2000kflac", 2000),
                ("320kmp3", 320),
                ("128kmp3", 0),
            ]:
                item = self._resolve_audio_key(rid, key)
                if not item:
                    continue
                fmt, bitrate = item["format"], item["bitrate"]
                if fmt == "flac" and bitrate >= max(minimum, 2000):
                    return [item]
                if fmt == "mp3" and bitrate >= minimum:
                    return [item]
                if minimum == 0:
                    return [item]
            return []

        results = []
        seen = set()
        for key in keys:
            item = self._resolve_audio_key(rid, key)
            if not item:
                continue
            sig = (item["format"], item["bitrate"])
            if sig in seen:
                continue
            seen.add(sig)
            results.append(item)
        return results

    @staticmethod
    def audio_quality_label(fmt: str, bitrate: int) -> str:
        if fmt == "mp3" and bitrate <= 128:
            return "标准 128K"
        if fmt == "mp3" and bitrate >= 320:
            return "高品 320K" if bitrate == 320 else f"MP3 {bitrate}K"
        if fmt == "flac" and bitrate >= 4000:
            return "Hi-Res FLAC"
        if fmt == "flac":
            return "无损 FLAC"
        return f"{fmt.upper()} {bitrate}K"

    def _resolve_mv_key(self, mv_id: int, key: str) -> Optional[dict]:
        headers = {
            "User-Agent": MV_USER_AGENT,
            "Accept-Encoding": "gzip",
            "Referer": "https://kuwo.cn/",
        }
        params = {
            "f": "web",
            "prod": "kwplayer_ar_12.1.6.0",
            "corp": "kuwo",
            "newver": 3,
            "vipver": "12.1.6.0",
            "source": "kwplayer_ar_12.1.6.0_40.apk",
            "p2p": 1,
            "approval": "false",
            "allpay": 1,
            "notrace": 0,
            "vipMode": 0,
            "type": "get_url_by_vid",
            "vid": str(mv_id),
            "quality": key,
            "secureScreen": 1,
            "short_mv": 1,
            "p2pid": 1,
            "h265": 1,
        }
        try:
            resp = requests.get(
                "https://anymatch.kuwo.cn/mobi.s",
                params=params,
                headers=headers,
                timeout=30,
            )
            resp.raise_for_status()
            data = {}
            for line in resp.text.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    data[k.strip()] = v.strip()
            url = data.get("url") or ""
            if not url:
                return None
            actual = (data.get("quality") or key).upper()
            if actual.startswith("S") and actual[1:].startswith("MP4"):
                actual = actual[1:]
            return {
                "url": url,
                "format": (data.get("format") or "mp4").lower(),
                "bitrate": int(data.get("bitrate") or 0),
                "quality": actual,
                "label": self.mv_quality_label(actual),
                "requested": key,
            }
        except Exception:
            return None

    def resolve_mv_urls(self, mv_id: int, quality_keys: Iterable[str]) -> list[dict]:
        keys = list(quality_keys)
        if "auto" in keys:
            # 接口会拿低清晰度顶替请求值，必须五档全部探测，按实际返回的 quality 取最高
            probe_keys = ["MP4BD", "MP4UL", "MP4HV", "MP4", "MP4L"]
            items: list[dict] = []
            with ThreadPoolExecutor(max_workers=len(probe_keys)) as pool:
                for item in pool.map(lambda k: self._resolve_mv_key(mv_id, k), probe_keys):
                    if item:
                        items.append(item)
            if not items:
                return []
            best = max(items, key=lambda it: MV_RANK.get(it["quality"], 0))
            return [best]

        results = []
        seen = set()
        for key in keys:
            item = self._resolve_mv_key(mv_id, key)
            if not item or item["quality"] in seen:
                continue
            seen.add(item["quality"])
            results.append(item)
        return results

    @staticmethod
    def mv_quality_label(quality: str) -> str:
        for item in MV_QUALITIES:
            if item["key"] == quality:
                return item["label"]
        return quality

    @staticmethod
    def sanitize_filename(name: str) -> str:
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "")
        name = re.sub(r"\s+", " ", name).strip(" .")
        return name[:120] or "未命名"

    @staticmethod
    def _probe_total(url: str, headers: dict) -> tuple[int, bool]:
        try:
            with requests.get(
                url,
                headers={**headers, "Range": "bytes=0-0"},
                stream=True,
                timeout=(15, 30),
            ) as resp:
                if resp.status_code == 206:
                    content_range = resp.headers.get("Content-Range", "")
                    total = (
                        int(content_range.rsplit("/", 1)[-1])
                        if "/" in content_range
                        else 0
                    )
                    return total, True
                return int(resp.headers.get("Content-Length") or 0), False
        except Exception:
            return 0, False

    @staticmethod
    def _make_progress_emitter(progress, total: int, start_time: float):
        state = {"done": 0, "time": start_time, "last_emit": 0.0}
        lock = threading.Lock()

        def emit(done: int, force: bool = False) -> None:
            now = time.time()
            with lock:
                if not force and now - state["last_emit"] < 0.25:
                    return
                dt = now - state["time"]
                speed = (done - state["done"]) / dt if dt > 0 else 0
                eta = (total - done) / speed if speed > 0 and total > 0 else 0
                state["done"] = done
                state["time"] = now
                state["last_emit"] = now
            if progress:
                progress(
                    {
                        "event": "file_progress",
                        "done": done,
                        "total": total,
                        "speed": speed,
                        "eta": eta,
                    }
                )

        return emit

    def _download_single(
        self,
        url: str,
        part: Path,
        headers: dict,
        total_hint: int,
        progress,
        cancel_event,
    ) -> None:
        offset = part.stat().st_size if part.exists() else 0
        start_time = time.time()
        total = total_hint
        for attempt in range(4):
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelled()
            try:
                req_headers = dict(headers)
                if offset > 0:
                    req_headers["Range"] = f"bytes={offset}-"
                with requests.get(
                    url, headers=req_headers, stream=True, timeout=(15, 90)
                ) as resp:
                    if resp.status_code == 206:
                        content_range = resp.headers.get("Content-Range", "")
                        if "/" in content_range:
                            total = int(content_range.rsplit("/", 1)[-1])
                        mode = "ab"
                    elif resp.status_code == 200:
                        # 服务器忽略了 Range，只能从头下载
                        offset = 0
                        total = int(resp.headers.get("Content-Length") or total_hint or 0)
                        mode = "wb"
                    else:
                        resp.raise_for_status()
                        continue
                    emit = self._make_progress_emitter(progress, total, start_time)
                    done = offset
                    with open(part, mode) as fh:
                        for chunk in resp.iter_content(chunk_size=524288):
                            if cancel_event is not None and cancel_event.is_set():
                                raise DownloadCancelled()
                            if not chunk:
                                continue
                            fh.write(chunk)
                            done += len(chunk)
                            emit(done)
                    emit(done, force=True)
                    return
            except DownloadCancelled:
                raise
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(1.0 * (attempt + 1))
                offset = part.stat().st_size if part.exists() else 0

    def _download_segmented(
        self,
        url: str,
        part: Path,
        headers: dict,
        total: int,
        progress,
        cancel_event,
    ) -> None:
        segments = min(4, max(2, total // (8 * 1024 * 1024)))
        chunk_size = total // segments
        ranges = []
        for i in range(segments):
            start = i * chunk_size
            end = total - 1 if i == segments - 1 else (i + 1) * chunk_size - 1
            ranges.append((start, end))

        with open(part, "wb") as fh:
            fh.truncate(total)

        start_time = time.time()
        emit = self._make_progress_emitter(progress, total, start_time)
        done = 0
        lock = threading.Lock()

        def worker(start: int, end: int) -> None:
            nonlocal done
            pos = start
            for attempt in range(5):
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled()
                try:
                    seg_headers = dict(headers)
                    seg_headers["Range"] = f"bytes={pos}-{end}"
                    with requests.get(
                        url, headers=seg_headers, stream=True, timeout=(15, 90)
                    ) as resp:
                        if resp.status_code != 206:
                            raise RangeNotSupported()
                        with open(part, "r+b") as fh:
                            fh.seek(pos)
                            for chunk in resp.iter_content(chunk_size=524288):
                                if cancel_event is not None and cancel_event.is_set():
                                    raise DownloadCancelled()
                                if not chunk:
                                    continue
                                fh.write(chunk)
                                with lock:
                                    done += len(chunk)
                                    current = done
                                emit(current)
                                pos += len(chunk)
                                if pos > end:
                                    break
                    if pos <= end:
                        raise IOError("分段下载不完整")
                    return
                except (DownloadCancelled, RangeNotSupported):
                    raise
                except Exception:
                    if attempt == 4:
                        raise
                    time.sleep(0.5 * (attempt + 1))

        with ThreadPoolExecutor(max_workers=segments) as pool:
            futures = [pool.submit(worker, start, end) for start, end in ranges]
            for future in as_completed(futures):
                future.result()
        emit(done, force=True)
        if done != total:
            raise IOError(f"分段下载不完整：{done}/{total}")

    def _download_one(
        self,
        url: str,
        dest: Path,
        is_mv: bool,
        label: str,
        progress: Optional[Callable[[dict], None]],
        cancel_event,
        skip_existing: bool,
        stats: dict,
    ) -> None:
        if dest.exists() and dest.stat().st_size > 0 and skip_existing:
            stats["skipped"] += 1
            if progress:
                progress({"event": "file_done", "name": dest.name, "status": "skipped", "size": dest.stat().st_size})
            return
        if dest.exists() and not skip_existing:
            stem, suffix = dest.stem, dest.suffix
            n = 2
            while dest.exists():
                dest = dest.with_name(f"{stem} ({n}){suffix}")
                n += 1

        if progress:
            progress({"event": "file_start", "name": dest.name, "label": label, "kind": "mv" if is_mv else "audio"})
        headers = {
            "User-Agent": MV_USER_AGENT if is_mv else self.http.headers.get("User-Agent"),
            "Referer": "https://kuwo.cn/" if is_mv else "https://www.kuwo.cn/",
            "Accept-Encoding": "identity",
        }
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        total, supports_range = self._probe_total(url, headers)
        try:
            if supports_range and total >= 8 * 1024 * 1024:
                try:
                    self._download_segmented(
                        url, part, headers, total, progress, cancel_event
                    )
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    with contextlib.suppress(Exception):
                        part.unlink()
                    if progress:
                        progress(
                            {
                                "event": "log",
                                "message": f"分段下载失败，改用单连接重试：{exc}",
                            }
                        )
                    self._download_single(
                        url, part, headers, total, progress, cancel_event
                    )
            else:
                self._download_single(
                    url, part, headers, total, progress, cancel_event
                )
            size = part.stat().st_size
            if size <= 0:
                raise KwApiError(-1, "下载内容为空")
            part.replace(dest)
            stats["ok"] += 1
            if is_mv:
                stats["mv_ok"] = stats.get("mv_ok", 0) + 1
            else:
                stats["audio_ok"] = stats.get("audio_ok", 0) + 1
            stats["total_bytes"] = stats.get("total_bytes", 0) + size
            if progress:
                progress({"event": "file_done", "name": dest.name, "status": "ok", "size": size})
        except DownloadCancelled:
            with contextlib.suppress(Exception):
                part.unlink()
            raise
        except Exception:
            with contextlib.suppress(Exception):
                part.unlink()
            raise


    def download_songs(
        self,
        songs: list[dict],
        options: dict,
        progress: Optional[Callable[[dict], None]] = None,
        cancel_event=None,
    ) -> dict:
        """批量下载音频和 MV。options:
        dir, audio(bool), audio_keys(list), mv(bool), mv_keys(list), skip_existing(bool),
        mv_dedupe(bool 自动模式下同名歌曲只保留最高清晰度)
        """
        root = Path(options.get("dir") or ".")
        root.mkdir(parents=True, exist_ok=True)
        stats = {
            "ok": 0,
            "skipped": 0,
            "failed": 0,
            "audio_ok": 0,
            "mv_ok": 0,
            "total_bytes": 0,
        }
        errors: list[str] = []
        total = len(songs)
        started_at = time.time()

        def emit(event: dict) -> None:
            if progress:
                progress(event)

        # 自动选最高时，同名歌曲只保留最高清晰度：旧的低清晰度文件移到备份目录
        mv_dedupe = bool(options.get("mv_dedupe")) and list(
            options.get("mv_keys") or []
        ) == ["auto"]
        if mv_dedupe and options.get("mv"):
            moved = dedupe_mv_dir(root, emit)
            if moved:
                emit(
                    {
                        "event": "log",
                        "message": f"已清理 {moved} 个低清晰度重复文件（移至 {MV_BACKUP_DIR}）",
                    }
                )
        mv_index = scan_mv_files(root) if mv_dedupe else {}

        try:
            for index, song in enumerate(songs):
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled()
                emit(
                    {
                        "event": "song_start",
                        "index": index + 1,
                        "total": total,
                        "name": song.get("name") or "",
                        "artist": song.get("artist") or "",
                    }
                )
                artist = self.sanitize_filename(song.get("artist") or "未知歌手")
                title = self.sanitize_filename(song.get("name") or f"rid{song.get('id')}")

                if options.get("audio"):
                    try:
                        audio_items = self.resolve_audio_urls(
                            int(song["id"]), options.get("audio_keys") or []
                        )
                    except Exception as exc:
                        audio_items = []
                        errors.append(f"{title} 音频解析失败：{exc}")
                    if not audio_items:
                        errors.append(f"{title} 没有可用音频")
                        emit({"event": "log", "message": f"{title} 没有可用音频"})
                    for item in audio_items:
                        ext = item["format"]
                        dest = root / f"{artist} - {title} [{item['label']}].{ext}"
                        try:
                            self._download_one(
                                item["url"], dest, False, item["label"],
                                progress, cancel_event, options.get("skip_existing", True), stats,
                            )
                        except DownloadCancelled:
                            raise
                        except Exception as exc:
                            stats["failed"] += 1
                            errors.append(f"{dest.name}：{exc}")
                            emit({"event": "log", "message": f"失败：{dest.name}：{exc}"})

                if options.get("mv"):
                    mv_id = int(song.get("mv_id") or 0)
                    if not mv_id:
                        emit({"event": "log", "message": f"{title} 没有 MV，跳过"})
                        continue
                    try:
                        mv_items = self.resolve_mv_urls(mv_id, options.get("mv_keys") or [])
                    except Exception as exc:
                        mv_items = []
                        errors.append(f"{title} MV 解析失败：{exc}")
                    if not mv_items:
                        errors.append(f"{title} 没有可用 MV")
                        emit({"event": "log", "message": f"{title} 没有可用 MV"})
                    base = f"{artist} - {title}"
                    for item in mv_items:
                        requested = item.get("requested")
                        if requested and item["quality"] != requested:
                            emit(
                                {
                                    "event": "log",
                                    "message": f"{title} 请求 {requested}，实际 {item['quality']}",
                                }
                            )
                        item_rank = MV_RANK.get(item["quality"], 0)
                        if mv_dedupe:
                            existing = mv_index.get(base) or []
                            best = max(existing, key=lambda e: e["rank"], default=None)
                            if best is not None and best["rank"] >= item_rank:
                                stats["skipped"] += 1
                                emit(
                                    {
                                        "event": "log",
                                        "message": f"跳过（已有 {best['label']}）：{best['path'].name}",
                                    }
                                )
                                continue
                        dest = root / f"{artist} - {title} [MV {item['label']}].mp4"
                        try:
                            self._download_one(
                                item["url"], dest, True, item["label"],
                                progress, cancel_event, options.get("skip_existing", True), stats,
                            )
                            if mv_dedupe:
                                for entry in list(mv_index.get(base) or []):
                                    if entry["rank"] >= item_rank:
                                        continue
                                    try:
                                        move_mv_to_backup(entry["path"], root / MV_BACKUP_DIR)
                                        emit(
                                            {
                                                "event": "log",
                                                "message": f"清理低清晰度：{entry['path'].name}（已由 {dest.name} 替代）→ {MV_BACKUP_DIR}/",
                                            }
                                        )
                                    except Exception as move_exc:
                                        emit(
                                            {
                                                "event": "log",
                                                "message": f"清理失败：{entry['path'].name}：{move_exc}",
                                            }
                                        )
                                mv_index[base] = [
                                    {"path": dest, "rank": item_rank, "label": item["label"]}
                                ]
                        except DownloadCancelled:
                            raise
                        except Exception as exc:
                            stats["failed"] += 1
                            errors.append(f"{dest.name}：{exc}")
                            emit({"event": "log", "message": f"失败：{dest.name}：{exc}"})
        except DownloadCancelled:
            elapsed = time.time() - started_at
            return {
                "ok": stats["ok"],
                "skipped": stats["skipped"],
                "failed": stats["failed"],
                "audio_ok": stats["audio_ok"],
                "mv_ok": stats["mv_ok"],
                "total_bytes": stats["total_bytes"],
                "elapsed": elapsed,
                "avg_speed": (
                    stats["total_bytes"] / elapsed / 1024 / 1024 if elapsed > 0 else 0
                ),
                "cancelled": True,
                "dir": str(root),
                "errors": errors[-20:],
            }

        elapsed = time.time() - started_at
        return {
            "ok": stats["ok"],
            "skipped": stats["skipped"],
            "failed": stats["failed"],
            "audio_ok": stats["audio_ok"],
            "mv_ok": stats["mv_ok"],
            "total_bytes": stats["total_bytes"],
            "elapsed": elapsed,
            "avg_speed": (
                stats["total_bytes"] / elapsed / 1024 / 1024 if elapsed > 0 else 0
            ),
            "cancelled": False,
            "dir": str(root),
            "errors": errors[-20:],
        }

    # ---------- 组合操作 ----------
    def add_songs_batched(
        self,
        pid: int,
        song_ids: Iterable[int],
        batch_size: int = 100,
        reverse_batches: bool = True,
        progress: Optional[Callable[[str], None]] = None,
    ) -> int:
        """分批加歌。pos=0 会把整批插到最前，因此默认倒序批次以保持原顺序。"""
        ids = [int(x) for x in song_ids]
        if not ids:
            return 0
        chunks = [ids[i : i + batch_size] for i in range(0, len(ids), batch_size)]
        order = list(enumerate(chunks))
        if reverse_batches:
            order.reverse()
        for idx, chunk in order:
            self.add_songs(pid, chunk, pos=0)
            if progress:
                progress(f"写入第 {idx + 1}/{len(chunks)} 批（{len(chunk)} 首）")
            time.sleep(0.25)
        return len(ids)

    @staticmethod
    def dedupe_songs(songs: Iterable[dict]) -> list[dict]:
        seen = set()
        out = []
        for s in songs:
            sid = int(s["id"])
            if sid in seen:
                continue
            seen.add(sid)
            out.append(s)
        return out

    def split_playlist(
        self,
        source_pid: int,
        cn_name: str,
        en_name: str,
        other_name: str,
        private: bool = True,
        batch_size: int = 100,
        progress: Optional[Callable[[str], None]] = None,
    ) -> dict:
        """按歌名语言拆分歌单，原歌单只读。"""
        def emit(msg: str) -> None:
            if progress:
                progress(msg)

        emit("读取源歌单...")
        source = self.get_playlist(source_pid)
        songs = self.dedupe_songs(source["songs"])
        groups = {"cn": [], "en": [], "other": []}
        for s in songs:
            groups[classify_song_name(s["name"])].append(s)
        emit(f"共 {len(songs)} 首：中文 {len(groups['cn'])}，英文 {len(groups['en'])}，其他 {len(groups['other'])}")

        existing_titles = {p["title"] for p in self.list_playlists(show_empty=True)}

        def unique(want: str) -> str:
            title = want
            n = 2
            while title in existing_titles:
                title = f"{want}({n})"
                n += 1
            existing_titles.add(title)
            return title

        plan = [
            ("cn", cn_name, groups["cn"]),
            ("en", en_name, groups["en"]),
            ("other", other_name, groups["other"]),
        ]
        created = []
        for key, want_title, items in plan:
            if not items:
                emit(f"跳过「{want_title}」：没有歌曲")
                created.append(
                    {"key": key, "title": want_title, "pid": 0, "expected": 0, "skipped": True}
                )
                continue
            title = unique((want_title or "").strip() or want_title)
            emit(f"创建歌单「{title}」...")
            pid = self.create_playlist(title, private=private)
            emit(f"写入「{title}」（{len(items)} 首）...")
            self.add_songs_batched(
                pid,
                [s["id"] for s in items],
                batch_size=batch_size,
                reverse_batches=True,
                progress=emit,
            )
            created.append(
                {"key": key, "title": title, "pid": pid, "expected": len(items), "skipped": False}
            )

        emit("校验结果...")
        time.sleep(1.5)
        for item in created:
            if item["skipped"]:
                item.update({"actual": 0, "missing": 0, "extra": 0})
                continue
            got = self.get_playlist(item["pid"])
            actual_ids = [s["id"] for s in got["songs"]]
            expected_ids = [s["id"] for s in groups[item["key"]]]
            item["actual"] = len(actual_ids)
            item["missing"] = len([x for x in expected_ids if x not in set(actual_ids)])
            item["extra"] = len([x for x in actual_ids if x not in set(expected_ids)])
            emit(
                f"「{item['title']}」期望 {item['expected']}，实际 {item['actual']}，"
                f"缺失 {item['missing']}，多余 {item['extra']}"
            )

        return {
            "source_pid": source_pid,
            "source_title": source["title"],
            "source_count": len(source["songs"]),
            "unique_count": len(songs),
            "groups": {k: len(v) for k, v in groups.items()},
            "created": created,
        }
