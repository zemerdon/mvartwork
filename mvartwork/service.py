"""Independent, library-scoped Media Vision artwork cache (stdlib only)."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, unquote
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError

VERSION = "0.3.0"
ORIGINS = {"artworks.thetvdb.com", "images.thetvdb.com",
           "thetvdb.com", "www.thetvdb.com", "image.tmdb.org"}
MAX_IMAGE = 12 * 1024 * 1024
MAX_JSON = 17 * 1024 * 1024
ID_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,100}$")
SHA_RE = re.compile(r"^[a-f0-9]{64}$")
KEYS = ("manager", "entity", "library_id", "season")
CREATE = """
CREATE TABLE IF NOT EXISTS artwork (
 manager TEXT NOT NULL CHECK(manager IN ('series','movie')),
 entity TEXT NOT NULL CHECK(entity IN ('series','season','movie')),
 library_id TEXT NOT NULL,
 season INTEGER NOT NULL DEFAULT -1,
 imdb_id TEXT, tvdb_id TEXT, tmdb_id TEXT,
 source_url TEXT, language TEXT, title TEXT,
 sha256 TEXT, mime TEXT, bytes INTEGER NOT NULL DEFAULT 0,
 pinned INTEGER NOT NULL DEFAULT 0,
 updated TEXT, error TEXT,
 PRIMARY KEY(manager,entity,library_id,season)
);
CREATE TABLE IF NOT EXISTS jobs (
 manager TEXT NOT NULL, entity TEXT NOT NULL, library_id TEXT NOT NULL,
 season INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 due REAL NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'pending',
 started_at REAL, PRIMARY KEY(manager,entity,library_id,season)
);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 at TEXT NOT NULL,
 manager TEXT NOT NULL CHECK(manager IN ('series','movie')),
 entity TEXT NOT NULL,
 library_id TEXT NOT NULL,
 season INTEGER NOT NULL,
 title TEXT,
 outcome TEXT NOT NULL CHECK(outcome IN ('downloaded','retry','failed','uploaded')),
 bytes INTEGER NOT NULL DEFAULT 0,
 duration_ms INTEGER NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0,
 detail TEXT
);
CREATE TABLE IF NOT EXISTS options (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT OR IGNORE INTO options(key,value) VALUES('paused','0');
INSERT OR IGNORE INTO options(key,value) VALUES('auto_sync','1');
INSERT OR IGNORE INTO options(key,value) VALUES('sync_request_id','0');
INSERT OR IGNORE INTO options(key,value)
 SELECT 'sync_request_series',value FROM options WHERE key='sync_request_id';
INSERT OR IGNORE INTO options(key,value)
 SELECT 'sync_request_movie',value FROM options WHERE key='sync_request_id';
INSERT OR IGNORE INTO options(key,value) VALUES('sync_stop_id','0');
INSERT OR IGNORE INTO options(key,value) VALUES('sync_stop_at','');
CREATE TABLE IF NOT EXISTS library_snapshot (
 manager TEXT NOT NULL CHECK(manager IN ('series','movie')),
 entity TEXT NOT NULL, library_id TEXT NOT NULL, season INTEGER NOT NULL,
 PRIMARY KEY(manager,entity,library_id,season)
);

"""

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def validated_key(d):
    manager, entity, library_id = (d.get(k) for k in KEYS[:3])
    if manager not in ("series","movie") or entity not in ("series","season","movie"):
        raise ValueError("Invalid manager or entity.")
    if (manager == "movie") != (entity == "movie"):
        raise ValueError("Movies and Series artwork must remain independently scoped.")
    if not isinstance(library_id, str) or not ID_RE.fullmatch(library_id):
        raise ValueError("Invalid local library ID.")
    season = d.get("season", -1)
    if type(season) is not int or not (-1 <= season <= 10000):
        raise ValueError("Invalid season number.")
    if entity == "season" and season < 0:
        raise ValueError("Season artwork requires an explicit season number.")
    if entity != "season" and season != -1:
        raise ValueError("Only season artwork accepts season number.")
    return manager, entity, library_id, season

def safe_url(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("Invalid artwork URL.")
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or parsed.hostname not in ORIGINS
        or parsed.username or parsed.password or parsed.port not in (None,443)
        or not parsed.path or parsed.fragment):
        raise ValueError("Artwork URL must use an approved HTTPS artwork host.")
    return value

def image_type(data):
    if data.startswith(b"\xff\xd8\xff"): return "image/jpeg", ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"): return "image/png", ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP": return "image/webp", ".webp"
    raise ValueError("Unsupported artwork content.")

class SafeRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        safe_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def fetch_image(url):
    safe_url(url)
    req = Request(url, headers={"User-Agent":"MediaVisionArtwork/0.1","Accept":"image/jpeg,image/png,image/webp"})
    with build_opener(SafeRedirects()).open(req, timeout=25) as response:
        actual = response.geturl()
        safe_url(actual)
        declared = response.headers.get("Content-Length")
        if declared and int(declared) > MAX_IMAGE:
            raise ValueError("Poster exceeds configured maximum size.")
        data = response.read(MAX_IMAGE + 1)
        if len(data) > MAX_IMAGE: raise ValueError("Poster exceeds configured maximum size.")
        image_type(data)
        return data

class Store:
    def __init__(self, folder, downloader=fetch_image):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.dbpath = self.folder / "artwork.sqlite3"
        self.blobs = self.folder / "blobs"
        self.blobs.mkdir(exist_ok=True)
        self.downloader = downloader
        self.lock = threading.RLock()
        self.closed = False
        with self.connect() as db:
            db.executescript(CREATE)
            # Additive, backward-compatible column for a v0.1.0 catalogue;
            # never rebuild, truncate or replace the user's poster database.
            columns={col["name"] for col in db.execute("PRAGMA table_info(artwork)")}
            if "title" not in columns:
                db.execute("ALTER TABLE artwork ADD COLUMN title TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS idx_artwork_browse ON artwork(manager,entity,library_id,season)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_artwork_imdb_reuse ON artwork(manager,entity,season,imdb_id)")
            job_columns={col["name"] for col in db.execute("PRAGMA table_info(jobs)")}
            if "started_at" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN started_at REAL")
            # A service crash during download must not strand queue entries.
            db.execute("UPDATE jobs SET state='retry',due=0,started_at=NULL WHERE state='running'")
            # Repair already-registered missing titles on addon upgrade too,
            # so the operator need not re-save or rescan the library.
            self._reuse_verified_imdb_posters(db)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.dbpath, timeout=20)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=20000")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def option(self, name):
        with self.connect() as db:
            row = db.execute("SELECT value FROM options WHERE key=?", (name,)).fetchone()
            return row["value"] if row else None

    def paused(self):
        return self.option("paused") == "1"

    def set_paused(self, value):
        with self.lock, self.connect() as db:
            db.execute("UPDATE options SET value=? WHERE key='paused'", ("1" if value else "0",))
            db.commit()

    def _reuse_verified_imdb_posters(self, db):
        missing=db.execute("""SELECT manager,entity,library_id,season,imdb_id
            FROM artwork WHERE sha256 IS NULL AND pinned=0
                AND imdb_id IS NOT NULL AND imdb_id<>''""").fetchall()
        for dest in missing:
            key=tuple(dest[k] for k in KEYS)
            matches=db.execute("""SELECT sha256,mime,bytes,pinned FROM artwork
                WHERE manager=? AND entity=? AND season=? AND library_id<>?
                    AND imdb_id=? AND sha256 IS NOT NULL""",
                (key[0],key[1],key[3],key[2],dest["imdb_id"])).fetchall()
            if len({(row["sha256"],row["mime"]) for row in matches})!=1:
                continue
            source=matches[0]
            if not self._blob(source["sha256"],source["mime"]).is_file():
                continue
            db.execute("""UPDATE artwork SET sha256=?,mime=?,bytes=?,pinned=?,
                updated=?,error=NULL WHERE manager=? AND entity=?
                AND library_id=? AND season=? AND sha256 IS NULL AND pinned=0""",
                (source["sha256"],source["mime"],source["bytes"],
                 source["pinned"],now(),*key))
            db.execute("""DELETE FROM jobs WHERE manager=? AND entity=?
                AND library_id=? AND season=?""",key)

    def register(self, data):
        key = validated_key(data)
        url = safe_url(data.get("source_url"))
        language = data.get("language") or None
        if language and (not isinstance(language,str) or not re.fullmatch(r"[A-Za-z-]{2,16}", language)):
            raise ValueError("Invalid poster language.")
        title=data.get("title")
        if title is not None:
            if not isinstance(title,str) or len(title)>300 or any(ord(c)<32 for c in title):
                raise ValueError("Invalid artwork title.")
            title=title.strip() or None
        ids = []
        for k in ("imdb_id","tvdb_id","tmdb_id"):
            v = data.get(k)
            if v is not None and (not isinstance(v,str) or len(v)>80 or not ID_RE.fullmatch(v)):
                raise ValueError("Invalid provider ID.")
            ids.append(v)
        with self.lock, self.connect() as db:
            before = db.execute("SELECT sha256,pinned FROM artwork WHERE manager=? AND entity=? AND library_id=? AND season=?", key).fetchone()
            db.execute("""INSERT INTO artwork(manager,entity,library_id,season,imdb_id,tvdb_id,tmdb_id,source_url,language,title)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(manager,entity,library_id,season) DO UPDATE SET
                 imdb_id=COALESCE(excluded.imdb_id,artwork.imdb_id),
                 tvdb_id=COALESCE(excluded.tvdb_id,artwork.tvdb_id),
                 tmdb_id=COALESCE(excluded.tmdb_id,artwork.tmdb_id),
                 source_url=COALESCE(excluded.source_url,artwork.source_url),
                 language=COALESCE(excluded.language,artwork.language),
                 title=COALESCE(excluded.title,artwork.title)""", (*key,*ids,url,language,title))
            current=db.execute("""SELECT sha256,pinned,imdb_id FROM artwork
                    WHERE manager=? AND entity=? AND library_id=? AND season=?""",key).fetchone()
            # IMDb is an actual shared provider identity, not title similarity.
            # Re-adding a Series after switching metadata source can reuse
            # the old cached bytes without a new external URL or download.
            if current["sha256"] is None and not current["pinned"] and current["imdb_id"]:
                matches=db.execute("""SELECT sha256,mime,bytes,pinned,updated
                    FROM artwork
                    WHERE manager=? AND entity=? AND season=?
                      AND library_id<>? AND imdb_id=?
                      AND sha256 IS NOT NULL""",
                    (key[0],key[1],key[3],key[2],current["imdb_id"])).fetchall()
                # Conflicting cached posters for the same provider identity
                # need operator selection, never arbitrary first-row wins.
                unique={(m["sha256"],m["mime"]) for m in matches}
                if len(unique)==1 and matches:
                    source=matches[0]
                    if self._blob(source["sha256"],source["mime"]).is_file():
                        db.execute("""UPDATE artwork SET sha256=?,mime=?,bytes=?,
                            pinned=?,updated=?,error=NULL
                            WHERE manager=? AND entity=? AND library_id=? AND season=?
                            AND sha256 IS NULL AND pinned=0""",
                            (source["sha256"],source["mime"],source["bytes"],
                             source["pinned"],now(),*key))
                        db.execute("""DELETE FROM jobs WHERE manager=? AND entity=?
                            AND library_id=? AND season=?""",key)
            current=db.execute("""SELECT sha256,pinned FROM artwork
                WHERE manager=? AND entity=? AND library_id=? AND season=?""",key).fetchone()
            if url and current["sha256"] is None and not current["pinned"]:
                self._enqueue(db,key)
            db.commit()
        return self.item(key)

    def library_status(self):
        with self.lock,self.connect() as db:
            opts=dict(db.execute("SELECT key,value FROM options WHERE key IN "
                "('auto_sync','sync_request_id','sync_request_series','sync_request_movie',"
                "'sync_stop_id','sync_stop_at','sync_progress_series','sync_progress_movie',"
                "'synced_series','synced_movie','completed_series','completed_movie',"
                "'snapshot_delta_series','snapshot_delta_movie')"))
            counts={manager:db.execute("SELECT count(*) FROM library_snapshot WHERE manager=?",
                                      (manager,)).fetchone()[0] for manager in ("series","movie")}
        def progress_for(manager):
            try:return json.loads(opts.get("sync_progress_"+manager,"{}"))
            except (ValueError,TypeError):return {}
        latest=int(opts.get("sync_request_id","0"))
        return {"autoSync":opts.get("auto_sync","1")=="1",
                "syncFenceVersion":1,
                "requestId":latest,
                "requested":{manager:int(opts.get("sync_request_"+manager,str(latest)))
                             for manager in ("series","movie")},
                "stopId":int(opts.get("sync_stop_id","0")),
                "stopAt":opts.get("sync_stop_at") or None,
                "progress":{manager:progress_for(manager) for manager in ("series","movie")},
                "completed":{"series":int(opts.get("completed_series","0")),
                             "movie":int(opts.get("completed_movie","0"))},
                "snapshots":counts,
                "lastSynced":{"series":opts.get("synced_series"),
                              "movie":opts.get("synced_movie")},
                "changes":{manager:json.loads(opts.get("snapshot_delta_"+manager,"{}"))
                           for manager in ("series","movie")}}

    def library_stale_preview(self):
        # Strictly passive. Only completed, recent manager snapshots may
        # identify stale entries. Never extrapolate a zero for missing input.
        from datetime import timedelta
        threshold=datetime.now(timezone.utc)-timedelta(minutes=60)
        with self.lock,self.connect() as db:
            opts=dict(db.execute("SELECT key,value FROM options"))
            request=int(opts.get("sync_request_id","0"))
            results={}
            total_stale=0
            for manager in ("series","movie"):
                last=opts.get("synced_"+manager)
                completed=int(opts.get("completed_"+manager,"0"))
                fresh=False
                if last:
                    try:
                        value=datetime.fromisoformat(last)
                        fresh=bool(value.tzinfo and value>=threshold)
                    except ValueError:
                        pass
                wanted=int(opts.get("sync_request_"+manager,str(request)))
                ready=fresh and (wanted==0 or completed>=wanted)
                if not ready:
                    results[manager]={"state":"awaitingSnapshot",
                                      "requestId":wanted,
                                      "lastSynced":last,"staleCount":None,
                                      "items":[],"truncated":False}
                    continue
                count=db.execute("SELECT count(*) FROM artwork WHERE manager=?",(manager,)).fetchone()[0]
                where="""SELECT manager,entity,library_id,season,title FROM artwork a
                    WHERE manager=? AND NOT EXISTS (
                      SELECT 1 FROM library_snapshot s
                      WHERE s.manager=a.manager AND s.entity=a.entity
                        AND s.library_id=a.library_id AND s.season=a.season)"""
                stale_count=db.execute("SELECT count(*) FROM ("+where+")",(manager,)).fetchone()[0]
                records=db.execute(where+" ORDER BY entity,library_id,season LIMIT 100",(manager,)).fetchall()
                results[manager]={
                    "state":"complete","requestId":completed,
                    "lastSynced":last,"staleCount":stale_count,
                    "registeredCount":count,
                    "cleanupGuardPassed":stale_count<=max(20,int(count*.30)),
                    "items":[{"manager":row["manager"],"entity":row["entity"],
                              "libraryId":row["library_id"],"season":row["season"],
                              "title":row["title"] or row["library_id"]} for row in records],
                    "truncated":stale_count>len(records)
                }
                total_stale+=stale_count
        return {"requestId":request,"byManager":results,"staleTotal":total_stale,
                "complete":all(row["state"]=="complete" for row in results.values())}

    def request_library_sync(self, data=None):
        data={} if data is None else data
        manager=data.get("manager","all")
        if manager not in ("all","series","movie"):
            raise ValueError("Sync manager must be all, series or movie.")
        with self.lock,self.connect() as db:
            row=db.execute("SELECT value FROM options WHERE key='sync_request_id'").fetchone()
            next_id=int(row[0] if row else "0")+1
            db.execute("INSERT INTO options(key,value) VALUES('sync_request_id',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(next_id),))
            for selected in ("series","movie"):
                if manager in ("all",selected):
                    db.execute("INSERT INTO options(key,value) VALUES(?,?) "
                               "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               ("sync_request_"+selected,str(next_id)))
                    queued={"state":"queued","requestId":next_id,
                            "processed":0,"total":0,"stage":"Waiting for Media Vision"}
                    db.execute("INSERT INTO options(key,value) VALUES(?,?) "
                               "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               ("sync_progress_"+selected,json.dumps(queued)))
        return self.library_status()

    def stop_library_sync(self):
        with self.lock,self.connect() as db:
            row=db.execute("SELECT value FROM options WHERE key='sync_stop_id'").fetchone()
            stop_id=int(row[0] if row else "0")+1
            db.execute("INSERT INTO options(key,value) VALUES('sync_stop_id',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(stop_id),))
            db.execute("INSERT INTO options(key,value) VALUES('sync_stop_at',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (datetime.now(timezone.utc).isoformat(),))
            for manager in ("series","movie"):
                # Also fence unreported legacy automatic work: no progress
                # record need exist when the operator presses Stop.
                request_row=db.execute("SELECT value FROM options WHERE key=?",
                                       ("sync_request_"+manager,)).fetchone()
                db.execute("INSERT INTO options(key,value) VALUES(?,?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           ("sync_stop_request_"+manager,request_row[0] if request_row else "0"))
                current=db.execute("SELECT value FROM options WHERE key=?",
                                   ("sync_progress_"+manager,)).fetchone()
                if not current:continue
                try: progress=json.loads(current[0])
                except (ValueError,TypeError):continue
                if progress.get("state") in ("running","queued"):
                    progress["state"]="stopping" if progress["state"]=="running" else "cancelled"
                    progress["stage"]="Cancellation requested" if progress["state"]=="stopping" else "Cancelled before starting"
                    db.execute("UPDATE options SET value=? WHERE key=?",
                               (json.dumps(progress),"sync_progress_"+manager))
        return self.library_status()

    def publish_library_progress(self, data):
        if not isinstance(data,dict) or data.get("manager") not in ("series","movie"):
            raise ValueError("Invalid library sync progress manager.")
        manager=data["manager"]
        request=data.get("requestId")
        processed=data.get("processed")
        total=data.get("total")
        run_id=data.get("runId")
        state=data.get("state")
        stage=data.get("stage")
        started=data.get("startedAt")
        failures=data.get("failures",0)
        stop_id=data.get("stopId")
        begin=data.get("begin",False)
        fenced=stop_id is not None
        if (type(begin) is not bool or (fenced and (type(stop_id) is not int or stop_id<0))
            or (begin and (not fenced or state!="running" or processed!=0))):
            raise ValueError("Invalid synchronization generation.")
        if (type(request) is not int or request<0 or
            type(processed) is not int or type(total) is not int or
            not (0<=processed<=total<=50000) or
            type(failures) is not int or not (0<=failures<=50000) or
            not isinstance(run_id,str) or not re.fullmatch(r"[a-f0-9]{32}",run_id) or
            state not in ("running","complete","failed","cancelled") or
            not isinstance(stage,str) or len(stage)>100 or
            any(ord(c)<32 for c in stage) or
            not isinstance(started,str) or len(started)>50):
            raise ValueError("Invalid library synchronization progress.")
        try:
            timestamp=datetime.fromisoformat(started.replace("Z","+00:00"))
            if timestamp.tzinfo is None:raise ValueError()
        except ValueError:
            raise ValueError("Invalid progress start time.")
        with self.lock,self.connect() as db:
            target=db.execute("SELECT value FROM options WHERE key=?",
                              ("sync_request_"+manager,)).fetchone()
            if target and int(target[0])!=request:
                raise ValueError("Stale library sync request ID.")
            current=db.execute("SELECT value FROM options WHERE key=?",
                               ("sync_progress_"+manager,)).fetchone()
            previous={}
            if current:
                try:previous=json.loads(current[0])
                except (ValueError,TypeError):pass
            same_request=previous.get("requestId")==request
            same_run=same_request and previous.get("runId")==run_id
            previous_state=previous.get("state") if same_request else None
            previous_stop=previous.get("stopId") if same_request else None
            stop_row=db.execute("SELECT value FROM options WHERE key='sync_stop_id'").fetchone()
            current_stop=int(stop_row[0] if stop_row else "0")
            # Only a worker bound to the exact running generation may
            # acknowledge cancellation. It cannot publish a snapshot or
            # reopen the stopped run, even if another auto run has begun.
            if (same_run and previous_state=="stopping" and
                (not fenced and previous_stop is None or fenced and previous_stop==stop_id)):
                if state in ("cancelled","failed"):
                    state="cancelled"
                    stage="Synchronization cancelled"
                else:
                    raise ValueError("Cancelled synchronization generation.")
            elif fenced:
                if stop_id!=current_stop:
                    raise ValueError("Stale synchronization stop generation.")
                if begin:
                    if same_run and (previous_state!="running" or previous_stop!=stop_id
                                     or previous.get("processed",0)>0):
                        raise ValueError("Cannot reopen completed synchronization.")
                    # A restarted Core can legitimately replace an abandoned run;
                    # the strictly newer begin fences all subsequent old writes.
                    if same_request and not same_run and previous_stop==stop_id and previous.get("startedAt"):
                        prior=datetime.fromisoformat(previous["startedAt"].replace("Z","+00:00"))
                        if timestamp<=prior:
                            raise ValueError("Stale synchronization run.")
                elif not (same_run and previous_stop==stop_id and previous_state=="running"):
                    raise ValueError("Synchronization run was not accepted or has ended.")
            else:
                # Legacy clients remain compatible for ordinary sync, but
                # cannot distinguish a retry of cancelled work from a new
                # automatic run. Require a new explicit request in that case.
                stopped_request=db.execute("SELECT value FROM options WHERE key=?",
                                           ("sync_stop_request_"+manager,)).fetchone()
                if same_request and previous_stop is not None:
                    raise ValueError("Synchronization generation required.")
                if stopped_request and request<=int(stopped_request[0]):
                    raise ValueError("Cancelled synchronization requires a new request or generation.")
                if previous_state=="cancelled":
                    if state=="cancelled":
                        return previous
                    raise ValueError("Cannot reopen cancelled synchronization.")
                if previous_state=="stopping":
                    raise ValueError("Cancelled synchronization generation.")
                if same_run and previous_state in ("complete","failed") and state=="running":
                    raise ValueError("Cannot reopen completed synchronization.")
            payload={"requestId":request,"runId":run_id,"manager":manager,
                     "processed":processed,"total":total,"state":state,
                     "stage":stage,"failures":failures,"startedAt":started,
                     "updatedAt":now()}
            if fenced:
                payload["stopId"]=stop_id
            db.execute("INSERT INTO options(key,value) VALUES(?,?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       ("sync_progress_"+manager,json.dumps(payload,sort_keys=True)))
        return payload

    def set_auto_sync(self, enabled):
        if type(enabled) is not bool: raise ValueError("Auto Sync must be Boolean.")
        with self.lock,self.connect() as db:
            db.execute("INSERT INTO options(key,value) VALUES('auto_sync',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",("1" if enabled else "0",))
        return self.library_status()

    def receive_library_snapshot(self, data):
        if not isinstance(data,dict) or data.get("manager") not in ("series","movie") or data.get("complete") is not True:
            raise ValueError("A verified complete manager library snapshot is required.")
        manager=data["manager"];records=data.get("records")
        request=data.get("requestId")
        stop_id=data.get("stopId")
        run_id=data.get("runId")
        fenced=stop_id is not None or run_id is not None
        if request is not None and (type(request) is not int or request<0):
            raise ValueError("Invalid snapshot request ID.")
        if fenced and (request is None or type(stop_id) is not int or stop_id<0
                       or not isinstance(run_id,str) or not re.fullmatch(r"[a-f0-9]{32}",run_id)):
            raise ValueError("Invalid snapshot generation.")
        if not isinstance(records,list) or not (1<=len(records)<=50000):
            raise ValueError("A complete, nonempty library snapshot is required.")
        unique=set()
        for row in records:
            if not isinstance(row,dict) or set(row)!={"entity","library_id","season"}:
                raise ValueError("Malformed library ID record.")
            key=validated_key({"manager":manager,**row})
            if key in unique:raise ValueError("Duplicate library ID in snapshot.")
            unique.add(key)
        with self.lock,self.connect() as db:
            current=db.execute("SELECT value FROM options WHERE key=?",
                               ("sync_request_"+manager,)).fetchone()
            latest=db.execute("SELECT value FROM options WHERE key='sync_request_id'").fetchone()
            expected=int(current[0] if current else (latest[0] if latest else "0"))
            if request is not None and request != expected:
                raise ValueError("Snapshot belongs to a superseded sync request.")
            status=db.execute("SELECT value FROM options WHERE key=?",
                              ("sync_progress_"+manager,)).fetchone()
            current_progress={}
            if status:
                try: current_progress=json.loads(status[0])
                except (ValueError,TypeError): pass
            if current_progress.get("requestId")==expected and current_progress.get("state") in ("stopping","cancelled"):
                raise ValueError("Cancelled sync cannot publish a completed snapshot.")
            if fenced:
                stop_row=db.execute("SELECT value FROM options WHERE key='sync_stop_id'").fetchone()
                if (stop_id!=int(stop_row[0] if stop_row else "0")
                    or current_progress.get("requestId")!=request
                    or current_progress.get("runId")!=run_id
                    or current_progress.get("stopId")!=stop_id
                    or current_progress.get("state")!="running"):
                    raise ValueError("Snapshot belongs to an inactive synchronization generation.")
            else:
                stopped_request=db.execute("SELECT value FROM options WHERE key=?",
                                           ("sync_stop_request_"+manager,)).fetchone()
                if stopped_request and (request is None or expected<=int(stopped_request[0])):
                    raise ValueError("Cancelled sync cannot publish a completed snapshot without a current request.")
                if current_progress.get("requestId")==expected and current_progress.get("stopId") is not None:
                    raise ValueError("Snapshot synchronization generation required.")
            previous={tuple(row) for row in db.execute(
                "SELECT manager,entity,library_id,season FROM library_snapshot WHERE manager=?",
                (manager,)).fetchall()}
            delta={"added":len(unique-previous),
                   "removed":len(previous-unique),
                   "unchanged":len(unique & previous),
                   "current":len(unique)}
            db.execute("INSERT INTO options(key,value) VALUES(?,?) ON CONFLICT(key) "
                       "DO UPDATE SET value=excluded.value",
                       ("snapshot_delta_"+manager,json.dumps(delta,sort_keys=True)))
            db.execute("DELETE FROM library_snapshot WHERE manager=?",(manager,))
            db.executemany("INSERT INTO library_snapshot(manager,entity,library_id,season) VALUES(?,?,?,?)",sorted(unique))
            db.execute("INSERT INTO options(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",("synced_"+manager,now()))
            db.execute("INSERT INTO options(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       ("completed_"+manager,str(expected)))
        return {"manager":manager,"count":len(unique),"complete":True}

    def remove_stale_artwork(self):
        from datetime import timedelta
        threshold=datetime.now(timezone.utc)-timedelta(minutes=60)
        with self.lock,self.connect() as db:
            opts=dict(db.execute("SELECT key,value FROM options WHERE key IN ('synced_series','synced_movie','sync_request_id','completed_series','completed_movie')"))
            managers=[]
            for manager in ("series","movie"):
                value=opts.get("synced_"+manager)
                if value:
                    try:
                        dt=datetime.fromisoformat(value)
                        if dt.tzinfo and dt>=threshold: managers.append(manager)
                    except ValueError: pass
            if not managers:raise ValueError("Sync Library before removing stale artwork.")
            latest=int(opts.get("sync_request_id","0"))
            if latest>0 and any(
                int(opts.get("completed_"+manager,"0")) <
                int(opts.get("sync_request_"+manager,str(latest)))
                for manager in managers):
                raise ValueError("Complete the requested Sync Library operation before removing stale artwork.")
            stale=[];total=0
            for manager in managers:
                total+=db.execute("SELECT count(*) FROM artwork WHERE manager=?",(manager,)).fetchone()[0]
                stale+=db.execute("""SELECT manager,entity,library_id,season,sha256,mime FROM artwork a
                    WHERE manager=? AND NOT EXISTS (SELECT 1 FROM library_snapshot s
                    WHERE s.manager=a.manager AND s.entity=a.entity
                      AND s.library_id=a.library_id AND s.season=a.season)""",(manager,)).fetchall()
            if len(stale)>max(20,int(total*.30)):
                raise ValueError("Stale count exceeds safe cleanup limits; verify the source library.")
            for row in stale:
                key=tuple(row[k] for k in KEYS)
                db.execute("DELETE FROM jobs WHERE manager=? AND entity=? AND library_id=? AND season=?",key)
                db.execute("DELETE FROM artwork WHERE manager=? AND entity=? AND library_id=? AND season=?",key)
            blobs=set()
            for row in stale:
                if row["sha256"] and row["mime"] and db.execute("SELECT count(*) FROM artwork WHERE sha256=?",(row["sha256"],)).fetchone()[0]==0:
                    blob=self._blob(row["sha256"],row["mime"])
                    if blob.is_file() and not blob.is_symlink():blobs.add(blob)
            db.commit()
            for blob in blobs: blob.unlink(missing_ok=True)
        return {"removedRecords":len(stale),"removedBlobs":len(blobs),"managers":managers,"untouchedMedia":True}

    def candidates(self, manager, entity, season=-1, search="", limit=20):
        if manager not in ("series","movie") or entity not in ("series","season","movie") or (
            (manager=="movie") != (entity=="movie")):
            raise ValueError("Invalid library manager or poster type.")
        if type(season) is not int or (entity=="season" and not (0<=season<=10000)) or (
            entity!="season" and season!=-1):
            raise ValueError("Invalid season number.")
        if not isinstance(search,str) or len(search)>120 or any(ord(ch)<32 for ch in search):
            raise ValueError("Invalid poster search text.")
        if type(limit) is not int or not (1<=limit<=30):
            raise ValueError("Invalid poster candidate limit.")
        term=search.strip().replace("!","!!").replace("%","!%").replace("_","!_")
        with self.connect() as db:
            rows=db.execute("""SELECT manager,entity,library_id,season,title,imdb_id,
                    tvdb_id,tmdb_id,sha256,pinned
                FROM artwork WHERE manager=? AND entity=? AND season=?
                    AND sha256 IS NOT NULL
                    AND (COALESCE(title,'') LIKE ? ESCAPE '!' OR
                        library_id LIKE ? ESCAPE '!' OR
                        COALESCE(imdb_id,'') LIKE ? ESCAPE '!')
                ORDER BY title COLLATE NOCASE, library_id
                LIMIT ?""",(manager,entity,season,*(["%"+term+"%"]*3),limit)).fetchall()
        return {"items":[dict(x) for x in rows]}

    def choose_cached(self, data):
        dest=validated_key(data)
        source=validated_key({
            "manager":data.get("source_manager"),"entity":data.get("source_entity"),
            "library_id":data.get("source_library_id"),
            "season":data.get("source_season",-1)})
        if dest[:2]!=source[:2] or dest[3]!=source[3] or dest==source:
            raise ValueError("Choose a different cached poster of the same library type and season.")
        with self.lock,self.connect() as db:
            row=db.execute("""SELECT sha256,mime,bytes FROM artwork
                WHERE manager=? AND entity=? AND library_id=? AND season=?""",source).fetchone()
            target=db.execute("""SELECT title FROM artwork WHERE manager=? AND entity=?
                AND library_id=? AND season=?""",dest).fetchone()
            if target is None: raise KeyError("Destination is not a registered artwork record.")
            if row is None or not row["sha256"] or not row["mime"] or not self._blob(
                row["sha256"],row["mime"]).is_file():
                raise ValueError("The selected cached poster is no longer available.")
            db.execute("""UPDATE artwork SET sha256=?,mime=?,bytes=?,pinned=1,
                updated=?,error=NULL WHERE manager=? AND entity=? AND library_id=? AND season=?""",
                (row["sha256"],row["mime"],row["bytes"],now(),*dest))
            db.execute("""DELETE FROM jobs WHERE manager=? AND entity=?
                AND library_id=? AND season=?""",dest)
            self._event(db,dest,target["title"],"uploaded",row["bytes"],
                        detail="Selected from existing cached poster")
            db.commit()
        return self.item(dest)

    def download_selected(self, data):
        key=validated_key(data)
        url=safe_url(data.get("url"))
        if not url: raise ValueError("Select an approved HTTPS poster URL.")
        with self.connect() as db:
            previous=db.execute("""SELECT sha256,pinned,source_url,imdb_id
                FROM artwork WHERE manager=? AND entity=? AND library_id=? AND season=?""",key).fetchone()
        if previous is None: raise KeyError("Destination is not a registered artwork record.")
        # Fetch before any database mutation: network, oversized data and
        # invalid images leave the previous poster and its manual lock intact.
        raw=self.downloader(url)
        digest,mime,length=self._save_blob(raw)
        with self.lock,self.connect() as db:
            target=db.execute("""SELECT sha256,pinned,source_url,imdb_id,title
                FROM artwork WHERE manager=? AND entity=? AND library_id=? AND season=?""",key).fetchone()
            if target is None or any(target[k]!=previous[k] for k in
                ("sha256","pinned","source_url","imdb_id")):
                raise ValueError("Artwork changed during download; select again.")
            db.execute("""UPDATE artwork SET sha256=?,mime=?,bytes=?,pinned=1,
                source_url=?,updated=?,error=NULL
                WHERE manager=? AND entity=? AND library_id=? AND season=?""",
                (digest,mime,length,url,now(),*key))
            db.execute("""DELETE FROM jobs WHERE manager=? AND entity=?
                AND library_id=? AND season=?""",key)
            self._event(db,key,target["title"],"uploaded",length,
                        detail="Downloaded selected approved URL")
            db.commit()
        return self.item(key)

    def _enqueue(self, db, key):
        db.execute("""INSERT INTO jobs(manager,entity,library_id,season,state,due,attempts)
          VALUES(?,?,?,?,'pending',0,0)
          ON CONFLICT(manager,entity,library_id,season) DO UPDATE SET
          state='pending',due=0,attempts=0,started_at=NULL""", key)

    def enqueue(self, data):
        key = validated_key(data)
        with self.lock, self.connect() as db:
            item = db.execute("SELECT source_url,pinned FROM artwork WHERE manager=? AND entity=? AND library_id=? AND season=?", key).fetchone()
            if item is None: raise KeyError("Artwork record was not registered.")
            if item["pinned"]: raise ValueError("Manually selected poster is locked.")
            if not item["source_url"]: raise ValueError("No approved poster URL is available.")
            self._enqueue(db,key)
            db.commit()
        return self.item(key)

    def _blob(self, digest, mime):
        ext = {"image/jpeg":".jpg","image/png":".png","image/webp":".webp"}[mime]
        return self.blobs / digest[:2] / (digest+ext)

    def _save_blob(self, data):
        if not data or len(data)>MAX_IMAGE: raise ValueError("Invalid artwork size.")
        mime,_ = image_type(data)
        digest = hashlib.sha256(data).hexdigest()
        file = self._blob(digest,mime)
        file.parent.mkdir(exist_ok=True)
        if not file.is_file():
            tmp = file.with_name(file.name + "." + str(os.getpid()) + "." + str(threading.get_ident()) + ".tmp")
            try:
                with tmp.open("xb") as f:
                    f.write(data); f.flush(); os.fsync(f.fileno())
                os.replace(tmp,file)
            finally:
                tmp.unlink(missing_ok=True)
        return digest,mime,len(data)

    def upload(self, data):
        key = validated_key(data)
        content = data.get("base64")
        if not isinstance(content,str) or len(content)>MAX_JSON:
            raise ValueError("Invalid manual artwork upload.")
        try: raw = base64.b64decode(content,validate=True)
        except (ValueError,base64.binascii.Error): raise ValueError("Invalid base64 image.")
        digest,mime,length = self._save_blob(raw)
        with self.lock,self.connect() as db:
            db.execute("""INSERT INTO artwork(manager,entity,library_id,season,sha256,mime,bytes,pinned,updated,error)
                VALUES(?,?,?,?,?,?,?,1,?,NULL)
                ON CONFLICT(manager,entity,library_id,season) DO UPDATE SET
                sha256=excluded.sha256,mime=excluded.mime,bytes=excluded.bytes,
                pinned=1,updated=excluded.updated,error=NULL""",(*key,digest,mime,length,now()))
            db.execute("DELETE FROM jobs WHERE manager=? AND entity=? AND library_id=? AND season=?",key)
            art=db.execute("SELECT title FROM artwork WHERE manager=? AND entity=? AND library_id=? AND season=?",key).fetchone()
            self._event(db,key,art["title"] if art else None,"uploaded",length)
            db.commit()
        return self.item(key)

    def item(self,key):
        with self.connect() as db:
            row = db.execute("SELECT * FROM artwork WHERE manager=? AND entity=? AND library_id=? AND season=?",key).fetchone()
        if row is None: raise KeyError("Artwork record not found.")
        return dict(row)

    def items(self, manager=None, missing=False, limit=100, offset=0):
        if manager not in (None,"series","movie"): raise ValueError("Invalid manager.")
        if type(limit)!=int or not (1<=limit<=200) or type(offset)!=int or not (0<=offset<=1000000):
            raise ValueError("Invalid pagination.")
        sql="SELECT * FROM artwork WHERE (? IS NULL OR manager=?) AND (?=0 OR sha256 IS NULL) ORDER BY manager,entity,library_id,season LIMIT ? OFFSET ?"
        with self.connect() as db:
            return [dict(x) for x in db.execute(sql,(manager,manager,1 if missing else 0,limit,offset))]

    def page(self, manager=None, entity="all", status="all", search="", limit=50, offset=0):
        if manager not in (None,"series","movie"):
            raise ValueError("Invalid manager.")
        if entity not in ("all","series","season","movie"):
            raise ValueError("Invalid artwork entity filter.")
        if status not in ("all","cached","missing","failed","locked"):
            raise ValueError("Invalid artwork status filter.")
        if not isinstance(search,str) or len(search)>120 or any(ord(ch)<32 for ch in search):
            raise ValueError("Invalid artwork search text.")
        if type(limit) is not int or not (1<=limit<=100) or type(offset) is not int or not (0<=offset<=1000000):
            raise ValueError("Invalid artwork pagination.")
        clauses=[]; args=[]
        if manager is not None:
            clauses.append("manager=?");args.append(manager)
        if entity!="all":
            clauses.append("entity=?");args.append(entity)
        if status=="cached":
            clauses.append("sha256 IS NOT NULL")
        elif status=="missing":
            clauses.append("sha256 IS NULL")
        elif status=="failed":
            clauses.append("error IS NOT NULL")
        elif status=="locked":
            clauses.append("pinned=1")
        if search.strip():
            # Escaped parameters; '%' and '_' are literal search text, not
            # user-controlled SQL wildcards. Search is scoped to one manager.
            term=search.strip().replace("!","!!").replace("%","!%").replace("_","!_")
            clauses.append("""(COALESCE(title,'') LIKE ? ESCAPE '!' OR
                library_id LIKE ? ESCAPE '!' OR
                COALESCE(imdb_id,'') LIKE ? ESCAPE '!' OR
                COALESCE(tvdb_id,'') LIKE ? ESCAPE '!' OR
                COALESCE(tmdb_id,'') LIKE ? ESCAPE '!')""")
            args.extend(["%"+term+"%"]*5)
        where=" WHERE "+" AND ".join(clauses) if clauses else ""
        with self.connect() as db:
            total=db.execute("SELECT count(*) FROM artwork"+where,args).fetchone()[0]
            rows=db.execute("""SELECT * FROM artwork"""+where+
                """ ORDER BY (title IS NULL),title COLLATE NOCASE,entity,library_id,season LIMIT ? OFFSET ?""",
                (*args,limit,offset)).fetchall()
        return {"items":[dict(row) for row in rows],"total":total,"offset":offset,
                "limit":limit,"hasMore":offset+len(rows)<total}

    def backfill_titles(self, data):
        # Repair display metadata for EXISTING registered IDs only. This
        # never creates poster entries, updates provider IDs, alters poster
        # hashes/pins or adds/reschedules a single download job.
        if not isinstance(data, dict) or data.get("manager") not in ("series", "movie"):
            raise ValueError("Series or movie manager is required.")
        manager=data["manager"]
        titles=data.get("titles")
        if not isinstance(titles,list) or not (1<=len(titles)<=200):
            raise ValueError("Provide between 1 and 200 title entries.")
        clean=[];unique=set()
        for row in titles:
            if not isinstance(row,dict) or set(row)!={"library_id","title"}:
                raise ValueError("Each title must include local ID and title.")
            key=row["library_id"];title=row["title"]
            if not isinstance(key,str) or not ID_RE.fullmatch(key) or key in unique:
                raise ValueError("Invalid or duplicate library ID.")
            if not isinstance(title,str) or not title.strip() or len(title)>300 or any(ord(c)<32 for c in title):
                raise ValueError("Invalid artwork display title.")
            unique.add(key);clean.append((title.strip(),manager,key))
        updated=0
        with self.lock,self.connect() as db:
            for title,scope,local_id in clean:
                changed=db.execute("""UPDATE artwork SET title=?
                    WHERE manager=? AND library_id=?
                    AND (title IS NULL OR title<>?)""",
                    (title,scope,local_id,title))
                updated+=changed.rowcount
            db.commit()
        return {"manager":manager,"submitted":len(clean),"updated":updated}

    def _event(self, db, key, title, outcome, length=0, duration_ms=0, attempts=0, detail=None):
        # No user credentials, provider request URL or raw network exception
        # text is persisted in the activity feed. Retain only bounded history.
        db.execute("""INSERT INTO events(at,manager,entity,library_id,season,title,
                    outcome,bytes,duration_ms,attempts,detail)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                   (now(),*key,title,outcome,int(length),int(duration_ms),int(attempts),detail))
        db.execute("""DELETE FROM events WHERE id <=
                      (SELECT MAX(id)-200 FROM events)""")

    def activity(self, manager=None, limit=12):
        if manager not in (None,"series","movie"):
            raise ValueError("Invalid activity manager.")
        if type(limit) is not int or not (1<=limit<=25):
            raise ValueError("Invalid activity history limit.")
        with self.lock,self.connect() as db:
            active=[dict(row) for row in db.execute("""
                SELECT j.manager,j.entity,j.library_id,j.season,j.attempts,
                       j.started_at,a.title
                FROM jobs j JOIN artwork a USING(manager,entity,library_id,season)
                WHERE j.state='running' AND (? IS NULL OR j.manager=?)
                ORDER BY j.started_at DESC LIMIT 2""",(manager,manager))]
            counts=[dict(row) for row in db.execute("""
                SELECT manager,state,COUNT(*) count FROM jobs
                WHERE (? IS NULL OR manager=?)
                GROUP BY manager,state""",(manager,manager))]
            recent=[dict(row) for row in db.execute("""
                SELECT e.id,e.at,e.manager,e.entity,e.library_id,e.season,
                       COALESCE(a.title,e.title) title,e.outcome,
                       e.bytes,e.duration_ms,e.attempts,e.detail
                FROM events e LEFT JOIN artwork a
                 ON e.manager=a.manager AND e.entity=a.entity AND
                    e.library_id=a.library_id AND e.season=a.season
                WHERE (? IS NULL OR e.manager=?)
                ORDER BY e.id DESC LIMIT ?""",(manager,manager,limit))]
        return {"active":active,"jobs":counts,"recent":recent,"paused":self.paused()}

    def poster(self,key):
        entry=self.item(key)
        digest,mime=entry["sha256"],entry["mime"]
        if not digest or not mime or not SHA_RE.fullmatch(digest):
            raise KeyError("Poster unavailable.")
        path=self._blob(digest,mime)
        if not path.is_file(): raise KeyError("Poster file missing.")
        return path.read_bytes(),mime

    def stats(self):
        with self.connect() as db:
            counts={k:[dict(x) for x in db.execute("""SELECT manager,
              COUNT(*) total, SUM(CASE WHEN sha256 IS NOT NULL THEN 1 ELSE 0 END) cached,
              SUM(CASE WHEN sha256 IS NULL THEN 1 ELSE 0 END) missing,
              SUM(CASE WHEN error IS NOT NULL THEN 1 ELSE 0 END) failed,
              SUM(pinned) pinned FROM artwork GROUP BY manager""")] for k in ("byManager",)}
            jobs=[dict(x) for x in db.execute("SELECT state,COUNT(*) count FROM jobs GROUP BY state")]
        return {"installed":True,"healthy":True,"version":VERSION,"paused":self.paused(),
                "byManager":counts["byManager"],"jobs":jobs,
                "storageBytes":sum(f.stat().st_size for f in self.blobs.glob("*/*") if f.is_file())}

    def process_next(self):
        if self.paused(): return False
        with self.lock,self.connect() as db:
            row=db.execute("""SELECT j.manager,j.entity,j.library_id,j.season,j.attempts,a.source_url,a.pinned
             FROM jobs j JOIN artwork a USING(manager,entity,library_id,season)
             WHERE j.state IN ('pending','retry') AND j.due<=? ORDER BY j.due LIMIT 1""",(time.time(),)).fetchone()
            if row is None: return False
            key=tuple(row[k] for k in KEYS)
            db.execute("UPDATE jobs SET state='running',started_at=? WHERE manager=? AND entity=? AND library_id=? AND season=?", (time.time(),*key))
            db.commit()
        started=time.monotonic()
        try:
            if row["pinned"] or not row["source_url"]:
                raise ValueError("Poster is locked or missing its source.")
            data=self.downloader(row["source_url"])
            digest,mime,length=self._save_blob(data)
            with self.lock,self.connect() as db:
                # Never replace manual artwork, even if it was uploaded while a job was running.
                updated=db.execute("""UPDATE artwork SET sha256=?,mime=?,bytes=?,updated=?,error=NULL
                   WHERE manager=? AND entity=? AND library_id=? AND season=? AND pinned=0""",
                   (digest,mime,length,now(),*key))
                db.execute("DELETE FROM jobs WHERE manager=? AND entity=? AND library_id=? AND season=?",key)
                if updated.rowcount:
                    # A concurrent manual upload may have pinned this image:
                    # never falsely report the discarded download as saved.
                    title=db.execute("SELECT title FROM artwork WHERE manager=? AND entity=? AND library_id=? AND season=?",key).fetchone()
                    self._event(db,key,title["title"] if title else None,"downloaded",
                                length,round((time.monotonic()-started)*1000),row["attempts"]+1)
                db.commit()
        except Exception as exc:
            attempts=row["attempts"]+1
            detail=str(exc)[:240] or type(exc).__name__
            with self.lock,self.connect() as db:
                updated=db.execute("""UPDATE jobs SET attempts=?,state=?,due=?,started_at=NULL
                  WHERE manager=? AND entity=? AND library_id=? AND season=? AND state='running'""",
                  (attempts,"failed" if attempts>=4 else "retry",
                   time.time()+min(3600,30*2**attempts),*key))
                if updated.rowcount:
                    db.execute("""UPDATE artwork SET error=? WHERE manager=? AND entity=?
                        AND library_id=? AND season=? AND pinned=0""",(detail,*key))
                    title=db.execute("SELECT title FROM artwork WHERE manager=? AND entity=? AND library_id=? AND season=?",key).fetchone()
                    # Only emit exception category. A manual upload that took
                    # ownership meanwhile must not acquire spurious errors.
                    self._event(db,key,title["title"] if title else None,
                                "failed" if attempts>=4 else "retry",0,
                                round((time.monotonic()-started)*1000),attempts,
                                type(exc).__name__)
                db.commit()
        return True

    def work_forever(self, stop):
        while not stop.wait(.8):
            try: self.process_next()
            except Exception: pass

class Handler(BaseHTTPRequestHandler):
    store:Store
    secret:str
    def log_message(self,*args): pass
    def send_json(self,code,obj):
        body=json.dumps(obj,separators=(",",":")).encode()
        self.send_response(code); self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def authorized(self):
        import hmac
        supplied=self.headers.get("X-MVArtwork-Key","")
        return bool(self.secret) and hmac.compare_digest(supplied,self.secret)
    def do_GET(self):
        if self.path=="/health": return self.send_json(200,{"status":"ok","service":"mvartwork","version":VERSION})
        if not self.authorized(): return self.send_json(401,{"error":"Unauthorized"})
        p=urlsplit(self.path); path=p.path
        try:
            if path=="/v1/status": return self.send_json(200,self.store.stats())
            if path=="/v1/library/status": return self.send_json(200,self.store.library_status())
            if path=="/v1/library/stale": return self.send_json(200,self.store.library_stale_preview())
            if path=="/v1/export":
                from mvartwork.backup import create_backup
                archive,size,counts=create_backup(self.store)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type","application/zip")
                    self.send_header("Content-Disposition",
                        'attachment; filename="mvartwork-backup.zip"')
                    self.send_header("Cache-Control","no-store")
                    self.send_header("Content-Length",str(size))
                    self.send_header("X-MVArtwork-Backup-Format","mvartwork-backup-v1")
                    self.end_headers()
                    while True:
                        chunk=archive.read(1024*1024)
                        if not chunk:break
                        self.wfile.write(chunk)
                finally:
                    archive.close()
                return
            if path=="/v1/activity":
                q=parse_qs(p.query)
                return self.send_json(200,self.store.activity(
                    manager=q.get("manager",[None])[0],
                    limit=int(q.get("limit",["12"])[0])))
            if path=="/v1/choices":
                q=parse_qs(p.query)
                return self.send_json(200,self.store.candidates(
                    manager=q.get("manager",[None])[0],
                    entity=q.get("entity",[None])[0],
                    season=int(q.get("season",["-1"])[0]),
                    search=q.get("search",[""])[0],
                    limit=int(q.get("limit",["20"])[0])))
            if path=="/v1/items":
                q=parse_qs(p.query); manager=q.get("manager",[None])[0]
                status=q.get("status",["missing" if q.get("missing",["0"])[0]=="1" else "all"])[0]
                return self.send_json(200,self.store.page(
                    manager=manager,entity=q.get("entity",["all"])[0],status=status,
                    search=q.get("search",[""])[0],
                    limit=int(q.get("limit",["50"])[0]),
                    offset=int(q.get("offset",["0"])[0])))
            if path.startswith("/v1/image/"):
                key=self.path_key(path,"/v1/image/")
                body,mime=self.store.poster(key)
                self.send_response(200); self.send_header("Content-Type",mime)
                self.send_header("Cache-Control","private,max-age=600")
                self.send_header("Content-Length",str(len(body))); self.end_headers()
                return self.wfile.write(body)
            return self.send_json(404,{"error":"Unknown route"})
        except (ValueError,KeyError) as exc:
            return self.send_json(404 if isinstance(exc,KeyError) else 400,{"error":str(exc)})
    def path_key(self,path,prefix):
        segments=[unquote(x) for x in path[len(prefix):].split("/")]
        if len(segments)!=4: raise ValueError("Expected manager/entity/local-ID/season.")
        return validated_key(dict(zip(KEYS,(segments[0],segments[1],segments[2],int(segments[3])))))
    def do_POST(self):
        if not self.authorized(): return self.send_json(401,{"error":"Unauthorized"})
        if self.path=="/v1/import":
            from mvartwork.backup import merge_backup,MAX_BACKUP
            import tempfile
            import zipfile
            length=self.headers.get("Content-Length")
            if (self.headers.get("Content-Type","").split(";")[0].strip()!="application/zip"
                or not length or not length.isdigit() or not 100<=int(length)<=MAX_BACKUP):
                return self.send_json(413,{"error":"Invalid or oversized MVArtwork backup upload."})
            if self.headers.get("X-MVArtwork-Import-Mode")!="safe-merge":
                return self.send_json(400,{"error":"Explicit safe-merge import mode required."})
            try:
                # Stream the incoming ZIP straight to a private, automatically
                # unlinked staging file. Never duplicate or buffer a 4 GiB
                # upload in RAM or retain an unverified archive on disk.
                with tempfile.NamedTemporaryFile(prefix=".mvartwork-import-upload-",
                    suffix=".zip",dir=self.store.folder,delete=True) as staged:
                    remaining=int(length)
                    while remaining:
                        chunk=self.rfile.read(min(1024*1024,remaining))
                        if not chunk:raise ValueError("Incomplete uploaded archive.")
                        remaining-=len(chunk)
                        staged.write(chunk)
                    staged.flush()
                    return self.send_json(200,merge_backup(self.store,Path(staged.name)))
            except (ValueError,zipfile.BadZipFile,sqlite3.DatabaseError) as exc:
                return self.send_json(400,{"error":str(exc)[:240]})
            except OSError:
                return self.send_json(503,{"error":"Artwork backup import unavailable; cache unchanged."})
        length=self.headers.get("Content-Length")
        if not length or not length.isdigit() or int(length)>MAX_JSON:
            return self.send_json(413,{"error":"Request too large."})
        try: body=json.loads(self.rfile.read(int(length)))
        except (ValueError,UnicodeDecodeError): return self.send_json(400,{"error":"Invalid JSON."})
        if not isinstance(body,dict): return self.send_json(400,{"error":"Expected object."})
        try:
            if self.path=="/v1/library/request": return self.send_json(200,self.store.request_library_sync(body))
            if self.path=="/v1/library/stop": return self.send_json(200,self.store.stop_library_sync())
            if self.path=="/v1/library/progress": return self.send_json(200,self.store.publish_library_progress(body))
            if self.path=="/v1/library/options": return self.send_json(200,self.store.set_auto_sync(body.get("enabled")))
            if self.path=="/v1/library/snapshot": return self.send_json(200,self.store.receive_library_snapshot(body))
            if self.path=="/v1/library/remove-stale": return self.send_json(200,self.store.remove_stale_artwork())
            if self.path=="/v1/items": return self.send_json(200,self.store.register(body))
            if self.path=="/v1/titles": return self.send_json(200,self.store.backfill_titles(body))
            if self.path=="/v1/upload": return self.send_json(200,self.store.upload(body))
            if self.path=="/v1/choose": return self.send_json(200,self.store.choose_cached(body))
            if self.path=="/v1/download-selected": return self.send_json(200,self.store.download_selected(body))
            if self.path=="/v1/refresh": return self.send_json(200,self.store.enqueue(body))
            if self.path=="/v1/pause":
                self.store.set_paused(True); return self.send_json(200,self.store.stats())
            if self.path=="/v1/resume":
                self.store.set_paused(False); return self.send_json(200,self.store.stats())
            if self.path=="/v1/scan":
                with self.store.lock,self.store.connect() as db:
                    db.execute("""INSERT INTO jobs(manager,entity,library_id,season,due,state,attempts)
                     SELECT manager,entity,library_id,season,0,'pending',0 FROM artwork
                     WHERE sha256 IS NULL AND source_url IS NOT NULL AND pinned=0
                     ON CONFLICT(manager,entity,library_id,season) DO UPDATE SET due=0,state='pending',attempts=0""")
                    db.commit()
                return self.send_json(200,self.store.stats())
            return self.send_json(404,{"error":"Unknown route"})
        except (ValueError,KeyError) as exc:
            return self.send_json(404 if isinstance(exc,KeyError) else 400,{"error":str(exc)})
        except sqlite3.OperationalError as exc:
            # Fixed reason only; do not expose SQL or file paths.
            code=getattr(exc,"sqlite_errorcode",0) or 0
            if (code & 255) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                return self.send_json(503,{"error":"Artwork database busy","code":"artwork_database_busy"})
            return self.send_json(500,{"error":"Artwork database operation failed","code":"artwork_database_error"})

def serve(folder,secret,port=9494):
    if not secret or len(secret)<24:
        raise ValueError("mvartwork requires a private shared token.")
    store=Store(folder)
    handler=type("ArtworkHandler",(Handler,),{"store":store,"secret":secret})
    stop=threading.Event()
    thread=threading.Thread(target=store.work_forever,args=(stop,),daemon=True)
    thread.start()
    httpd=ThreadingHTTPServer(("127.0.0.1",port),handler)
    try: httpd.serve_forever(poll_interval=.2)
    finally: stop.set();httpd.server_close();thread.join(timeout=3)
