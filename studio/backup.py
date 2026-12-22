"""Create, verify or restore a Studio SQLite bundle, offline from the Studio server.

Only the single database is included; it can contain private project records and
is NOT encrypted. Anything already in database rows remains private backup data.
No external files, OS/environment credentials, model weights, worktree contents,
session tokens or approval capabilities are collected. Do not boot a
backup bundle itself: restore it into a new isolated directory first. SHA-256
detects damage, not hostile re-signing of a bundle. Use a trusted storage location.
"""
import argparse
from contextlib import closing,contextmanager
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import time

FORMAT="studio-backup-1"
DB="studio.sqlite3"
MANIFEST="manifest.json"
MAX_DB=2*1024**3
MAX_TIME=180
# Reviewed SQLite schema fingerprints per table, incl. its indexes/immutable triggers.
# Fail closed on unknown versions, extensions, custom triggers or incomplete schemas.
SCHEMA={
  "checkpoints": "d5e5e0cab7fafa15855866e2ee1f47e834c8a41819ccc5d55006a2d50f01bea2",
  "folders": "d6702bb4309d82c83ebc5960d15d039a0dec3c18ea1de9543577e742bb9c1635",
  "studio_architecture_versions": "4e432b8b007aca4dd8dd66f96d33b2727dc0b0f842ac6a5441c2e474c68fb9a3",
  "studio_audit_jobs": "7da07f1d883d046613f846c86ddaa474c5a23d2dad0126014da89e7ab38958dc",
  "studio_evo_candidates": "66fe560c016d6ec218a30b496ea1665407414030e19398a29ff5d702d6fffdf5",
  "studio_evo_feedback": "e22de0c19a95b6fd3479bde7709b38ec010f3f6867369f54ea275e1a7bbd0d3c",
  "studio_evo_revisions": "9418db6bc98b733f24583505e0037dfdaa920d6a95a102fffd1a9e948681b773",
  "studio_evo_skills": "6e3856137765df39f1b61cd8a950c1d8bb16e909ea6b33172de5b237526e0e5a",
  "studio_goal_steps": "b0abd68c87ea0498fc23a325a58c86beb0071cb36572d5e87a4c7e807c5520c0",
  "studio_memory_items": "6d2fec27fd06762af3eff7215aed994acaf3a0cdbbc6a8accfa935457d10590d",
  "studio_memory_revisions": "8fb52f4bf58158a7f390a5534fb19acf99a3614fe4b14999ce571a708024ffde",
  "studio_pmap_snapshots": "8473a1dc6a6b692024064a4a7af4a598de6d09fc3f13d346088f9ba8ce06eda4",
  "studio_recommendation_selections": "a45946ad6d3361b2eed0b8b307e082c3152cad06fde840a16379092489d7cce0",
  "studio_recovery_events": "beb33af32d5032ddf1fa90023a6655a0d56dc0c113a6395402ec6dd336127d7f",
  "studio_recovery_sessions": "8f3b776b2f6712525b39f4df549b943ef5edb6041860719dc9ef3c5bc505c2ac",
  "studio_router_runs": "c283f79a21848a00ef235078ef48b37c5553488bafd2ca499fb2886fe666ce98",
  "studio_worktree_reviews": "29ac68c5f15bb8ac1347171075bf6425337e017e95050ce149123365272e7411",
  "studio_worktrees": "b33eb42fbd0c527b49bb43fd5be5de10ebdeaf0c28417153655c5cc2caebd00b",
  "studio_goal_events": "20331a981df12875bbe97c8992bc3e06b88a58da9cfcc89e26e68342b6633493",
  "studio_goal_plans": "d4c362ef2593e3a729c78d1dff33c3c11a341f3f8e3db0883ed4b54dde678183",
  "goals": "b3bf6a267646e7ba47054db98f42c172293031eb69957dacb42d66a8360d3c57"
}
GROUPS=(
    {"folders","goals","checkpoints"},
    {"studio_goal_plans","studio_goal_steps","studio_goal_events"},
    {"studio_memory_items","studio_memory_revisions"},
    {"studio_recovery_sessions","studio_recovery_events"},
    {"studio_evo_feedback","studio_evo_candidates","studio_evo_revisions","studio_evo_skills"},
)
FIELDS={"format","database","created_utc","size_bytes","sha256","schema_sha256"}
_BAD_NAME=re.compile(r'^(?:aux|con|prn|nul|com[1-9]|lpt[1-9])(?:\.|$)',re.I)
_HEX=re.compile(r"[a-f0-9]{64}\Z")


class BackupError(ValueError):pass


def _fail(s):raise BackupError(s)


def _json(obj):return json.dumps(obj,ensure_ascii=False,allow_nan=False,separators=(",",":"),sort_keys=True)


def _now():return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _path(v):
    if not isinstance(v,(str,os.PathLike)):_fail("An explicit absolute local path is required.")
    p=Path(v)
    if (not p.is_absolute() or p==p.parent or ".." in p.parts or str(p).startswith(("\\\\","//"))
            or any(c in str(p) for c in ("\0","\n","\r"))):
        _fail("An explicit absolute local path without traversal is required.")
    for part in p.parts[1:]:
        if (part.endswith(("."," ")) or _BAD_NAME.search(part) or any(ord(c)<32 or c in ':*?<>|"' for c in part)):
            _fail("Unsupported local path.")
    if os.name=="nt":
        # A drive letter is not proof of locality: reject mapped SMB/remote volumes too.
        import ctypes
        kind=ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(p.anchor))
        if kind not in (2,3,6):_fail("A local disk or removable local volume is required.")
    elif sys.platform.startswith("linux"):
        # Check the longest containing mount, but never traverse the requested path to discover it.
        with open("/proc/self/mountinfo",encoding="utf-8",errors="strict") as mounts:
            best=-1;fstype=""
            for line in mounts:
                left,sep,right=line.partition(" - ");cols=left.split();rest=right.split()
                if not sep or len(cols)<5 or len(rest)<2:continue
                mount=Path(re.sub(r"\\([0-7]{3})",lambda x:chr(int(x[1],8)),cols[4]))
                if len(mount.parts)>best and p.is_relative_to(mount):best=len(mount.parts);fstype=rest[0]
            if best<0 or fstype.startswith(("nfs","smb","cifs","fuse","ceph","gluster","davfs","afs","9p")):
                _fail("A verified local filesystem is required.")
    return p


def _link(s):
    return stat.S_ISLNK(s.st_mode) or bool(getattr(s,"st_file_attributes",0)&0x400)


def _dirs(p):
    for d in (*reversed(p.parents),p):
        st=d.lstat()
        if _link(st) or not stat.S_ISDIR(st.st_mode):_fail("Directories must not be links or reparse points.")


def _file(p,limit=MAX_DB):
    _dirs(p.parent);s=p.lstat()
    if (_link(s) or not stat.S_ISREG(s.st_mode) or s.st_nlink!=1 or s.st_size>limit):
        _fail("Expected a bounded ordinary single-link file.")
    return s


def _fresh_dir(p):
    _dirs(p.parent)
    if os.path.lexists(p):_fail("Destination must be a brand-new directory; nothing was overwritten.")
    p.mkdir(mode=0o700,parents=False,exist_ok=False)
    _dirs(p)


def _new(p):
    flags=os.O_CREAT|os.O_EXCL|os.O_WRONLY|getattr(os,"O_BINARY",0)|getattr(os,"O_NOFOLLOW",0)
    return os.fdopen(os.open(p,flags,0o600),"wb")


def _samefile(s,t):
    return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns)==(t.st_dev,t.st_ino,t.st_size,t.st_mtime_ns)


@contextmanager
def _read(p,limit):
    pre=_file(p,limit)
    fd=os.open(p,os.O_RDONLY|getattr(os,"O_BINARY",0)|getattr(os,"O_NOFOLLOW",0))
    with os.fdopen(fd,"rb") as f:
        opened=os.fstat(f.fileno())
        if not _samefile(pre,opened) or opened.st_nlink!=1:_fail("File identity changed.")
        yield f
        if not _samefile(opened,os.fstat(f.fileno())) or not _samefile(pre,_file(p,limit)):
            _fail("File changed during verification.")


def _hash(p,out=None):
    h=hashlib.sha256();n=0
    with _read(p,MAX_DB) as f:
        while chunk:=f.read(1024*1024):
            h.update(chunk);n+=len(chunk)
            if n>MAX_DB:_fail("SQLite file exceeds the supported size.")
            if out is not None:out.write(chunk)
    return n,h.hexdigest()


def _open(p,mode,immutable=False):
    uri=p.as_uri()+"?mode="+mode+("&immutable=1" if immutable else "")
    cx=sqlite3.connect(uri,uri=True,timeout=5,isolation_level=None)
    try:
        cx.execute("PRAGMA trusted_schema=OFF")
        cx.execute("PRAGMA foreign_keys=ON")
        if mode=="ro":cx.execute("PRAGMA query_only=ON")
        if hasattr(cx,"setlimit"):
            cx.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,32*1024**2)
            cx.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED,0)
        end=time.monotonic()+MAX_TIME
        cx.set_progress_handler(lambda:int(time.monotonic()>end),50000)
        return cx
    except BaseException:
        cx.close();raise


def _schema(cx):
    rows=cx.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name LIMIT 257").fetchall()
    if not 3<=len(rows)<=256:_fail("Unknown or oversized Studio schema.")
    grouped={}
    for typ,name,t,sql in rows:
        if t not in SCHEMA or typ not in ("index","trigger","table") or (sql is not None and len(sql)>65536):
            _fail("The database contains unsupported schema objects.")
        grouped.setdefault(t,[]).append([typ,name,sql])
    tables=set(grouped)
    if not GROUPS[0]<=tables or any(tables&g and not g<=tables for g in GROUPS):
        _fail("Incomplete Studio schema.")
    for name,items in grouped.items():
        h=hashlib.sha256(_json(items).encode()).hexdigest()
        if h!=SCHEMA[name]:_fail("An unrecognized Studio table, index, or trigger was found.")
    return tables,hashlib.sha256(_json({n:SCHEMA[n] for n in tables}).encode()).hexdigest()


def _integrity(cx):
    tables,h=_schema(cx)
    if cx.execute("PRAGMA integrity_check(1)").fetchall()!=[("ok",)] or cx.execute("PRAGMA foreign_key_check").fetchone():
        _fail("SQLite integrity or relationship verification failed.")
    return tables,h


def _publish(tmp,out):
    # On Windows rename never replaces an existing destination; POSIX link is exclusive.
    if os.name=="nt":os.rename(tmp,out)
    else:
        os.link(tmp,out,follow_symlinks=False);tmp.unlink()


def _sync_dir(p):
    if os.name!="nt" and hasattr(os,"O_DIRECTORY"):
        fd=os.open(p,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)


def _discard(tmp):
    # Only an exactly named, tool-created temporary in the new output directory. No recursion.
    try:
        if not _link(tmp.lstat()) and tmp.is_file():tmp.unlink()
    except OSError:pass


def _sides(db):
    result={}
    for ext in ("-wal","-shm","-journal"):
        p=Path(str(db)+ext)
        if os.path.lexists(p):result[ext]=_file(p,MAX_DB)
    return result


def _raw_copy(src,db):
    # Quiescent WAL databases may have no sidecars. Opening them normally even mode=ro
    # can create WAL/SHM files in their directory. Copy stable main bytes privately,
    # then check no WAL appeared; never open a live WAL using immutable=1.
    if _sides(src):_fail("WAL state changed during capture; retry.")
    with _new(db) as out:
        _hash(src,out);out.flush();os.fsync(out.fileno())
    if _sides(src):_fail("WAL state changed during capture; retry.")


def _snapshot(src,tmp):
    info=_file(src)
    if info.st_size<100:_fail("Expected a valid Studio database.")
    with _read(src,MAX_DB) as f:header=f.read(100)
    if header[:16]!=b"SQLite format 3\0":_fail("Expected a SQLite database.")
    sides=_sides(src)
    if "-journal" in sides:_fail("A rollback journal is present; retry when the writer is idle.")
    if ("-wal" in sides)!=("-shm" in sides):_fail("WAL sidecars are incomplete; retry.")
    if header[18:20]==b"\x02\x02" and not sides:
        _raw_copy(src,tmp);return
    with _new(tmp):pass
    with closing(_open(src,"ro")) as r,closing(_open(tmp,"rw")) as w:
        r.execute("BEGIN")
        _schema(r)
        size=r.execute("PRAGMA page_size").fetchone()[0]
        end=time.monotonic()+MAX_TIME
        def progress(status,remaining,total):
            if total*size>MAX_DB or time.monotonic()>end:_fail("Snapshot limit exceeded.")
        r.backup(w,pages=256,progress=progress,sleep=0.05)
    after=_file(src)
    if (after.st_dev,after.st_ino)!=(info.st_dev,info.st_ino):_fail("The original database was replaced during backup.")


def _seal(db,*,redact_leases=False):
    with closing(_open(db,"rw")) as cx:
        tables,_=_integrity(cx)
        if redact_leases:
            # Copy history and lifecycle from one snapshot, not transferable live worker fences.
            cx.execute("BEGIN IMMEDIATE")
            try:
                if "studio_audit_jobs" in tables:
                    cx.execute("UPDATE studio_audit_jobs SET owner=NULL,expires=NULL WHERE owner IS NOT NULL OR expires IS NOT NULL")
                if "studio_router_runs" in tables:
                    cx.execute("UPDATE studio_router_runs SET claim=NULL,expires=NULL WHERE claim IS NOT NULL OR expires IS NOT NULL")
                if "studio_worktree_reviews" in tables:
                    cx.execute("UPDATE studio_worktree_reviews SET writer=NULL WHERE writer IS NOT NULL")
                cx.commit()
            except BaseException:cx.rollback();raise
        # Work only on our private copy. Remove obsolete/free-page content, discard WAL dependency.
        if cx.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower()!="delete":_fail("Unable to seal snapshot.")
        cx.execute("PRAGMA secure_delete=ON")
        if hasattr(cx,"setlimit"):cx.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED,1)  # VACUUM uses one internal transient database
        cx.execute("VACUUM")
        if hasattr(cx,"setlimit"):cx.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED,0)
        _,h=_integrity(cx)
    if _sides(db):_fail("Snapshot is not a self-contained database.")
    with db.open("r+b") as f:os.fsync(f.fileno())
    return h


def _bundle(bundle):
    _dirs(bundle)
    with os.scandir(bundle) as it:
        names=[]
        for ent in it:
            names.append(ent.name)
            if len(names)>2:_fail("Backup bundle contains unexpected files.")
    if set(names)!={DB,MANIFEST}:_fail("Expected exactly the manifest and sealed Studio database.")
    with _read(bundle/MANIFEST,8192) as f:
        def unique(pairs):
            obj=dict(pairs)
            if len(obj)!=len(pairs):_fail("The manifest contains duplicate fields.")
            return obj
        m=json.loads(f.read().decode("utf-8"),object_pairs_hook=unique)
    if (type(m) is not dict or set(m)!=FIELDS or m["format"]!=FORMAT or m["database"]!=DB
            or type(m["size_bytes"]) is not int or not 1<=m["size_bytes"]<=MAX_DB
            or any(type(m[k]) is not str or not _HEX.fullmatch(m[k]) for k in ("sha256","schema_sha256"))
            or type(m["created_utc"]) is not str or len(m["created_utc"])>40):
        _fail("Unsupported or damaged backup manifest.")
    try:
        stamp=datetime.fromisoformat(m["created_utc"])
        if stamp.utcoffset()!=timezone.utc.utcoffset(stamp):_fail("Invalid backup timestamp.")
    except (ValueError,TypeError,AssertionError):_fail("Invalid backup timestamp.")
    return m


def create_backup(source,out):
    """Online read-only SQLite snapshot. Output directory is exclusive and is never reused."""
    src,folder=_path(source),_path(out)
    _file(src);_fresh_dir(folder)
    temp=folder/(".incomplete-"+secrets.token_hex(16));mtmp=folder/(".manifest-"+secrets.token_hex(16))
    try:
        _snapshot(src,temp);schema=_seal(temp,redact_leases=True);size,h=_hash(temp)
        m={"format":FORMAT,"database":DB,"created_utc":_now(),"size_bytes":size,"sha256":h,"schema_sha256":schema}
        with _new(mtmp) as f:f.write((_json(m)+"\n").encode());f.flush();os.fsync(f.fileno())
        _publish(temp,folder/DB);_publish(mtmp,folder/MANIFEST);_sync_dir(folder)
        return verify_backup(folder)
    finally:_discard(temp);_discard(mtmp)


def verify_backup(bundle):
    folder=_path(bundle);m=_bundle(folder);db=folder/DB
    if _hash(db)!=(m["size_bytes"],m["sha256"]):_fail("Backup checksum mismatch.")
    before=_file(db)
    with closing(_open(db,"ro",True)) as cx:
        _,h=_integrity(cx)
    if h!=m["schema_sha256"] or not _samefile(before,_file(db)):_fail("Backup schema or identity mismatch.")
    return m


def _inert(cx,tables):
    stamp=_now();now=time.time();counts={}
    def change(label,sql,args=()):counts[label]=cx.execute(sql,args).rowcount
    if "studio_audit_jobs" in tables:
        change("audit_jobs_interrupted","""UPDATE studio_audit_jobs SET state='interrupted',owner=NULL,expires=NULL,
               error='Restored offline; not resumed.',updated=? WHERE state IN ('queued','running')""",(stamp,))
        cx.execute("UPDATE studio_audit_jobs SET owner=NULL,expires=NULL WHERE owner IS NOT NULL OR expires IS NOT NULL")
    if "studio_router_runs" in tables:
        change("router_runs_interrupted","""UPDATE studio_router_runs SET state='interrupted',claim=NULL,expires=NULL,
               error='Restored offline; not resumed.',updated=? WHERE state IN ('planned','queued','running')""",(stamp,))
        cx.execute("UPDATE studio_router_runs SET claim=NULL,expires=NULL WHERE claim IS NOT NULL OR expires IS NOT NULL")
    if "studio_evo_candidates" in tables:
        change("benchmarks_interrupted","""UPDATE studio_evo_candidates SET state='interrupted',version=version+1,updated=?
            WHERE state IN ('queued','running')""",(stamp,))
        # Old accepted revisions remain immutable history, but no restored compact variant becomes active.
        change("profiles_reset","""INSERT INTO studio_evo_revisions(folder,role,revision,variant,candidate_id,model,model_digest,
                policy_digest,benchmark_hash,evaluator_version,action,previous_revision,created)
            SELECT a.folder,a.role,a.revision+1,'baseline',NULL,'','','','','','restore',a.revision,?
              FROM studio_evo_revisions a WHERE a.variant!='baseline' AND NOT EXISTS
              (SELECT 1 FROM studio_evo_revisions b WHERE a.folder=b.folder AND a.role=b.role AND b.revision>a.revision)""",(stamp,))
    if "studio_goal_plans" in tables:
        # A half-finished external receipt must never be resubmitted. Reserve the full unknown charge.
        mark="""EXISTS(SELECT 1 FROM studio_goal_steps s WHERE s.run=studio_goal_plans.id AND s.state IN ('reserved','linked'))"""
        cx.execute("""INSERT INTO studio_goal_events(run,event,state,created)
                    SELECT id,'restored_in_flight','halted',? FROM studio_goal_plans
                    WHERE state NOT IN ('completed','cancelled','halted') AND """+mark,(now,))
        change("plans_halted_ambiguous","""UPDATE studio_goal_plans SET state='halted',stop_reason='ambiguous',
                review_key=NULL,version=version+1,updated=? WHERE state NOT IN ('completed','cancelled','halted') AND """+mark,(now,))
        change("steps_ambiguous","""UPDATE studio_goal_steps SET state='ambiguous',outcome='ambiguous',
            charged_tokens=COALESCE(charged_tokens,reserved_tokens),review_ok=0 WHERE state IN ('reserved','linked')""")
        cx.execute("UPDATE studio_goal_steps SET review_ok=0 WHERE review_ok!=0")
        cx.execute("""INSERT INTO studio_goal_events(run,event,state,created)
                     SELECT id,'restored_paused','paused',? FROM studio_goal_plans WHERE state='active'""",(now,))
        change("plans_paused","""UPDATE studio_goal_plans SET state='paused',stop_reason='restart_paused',
                   review_key=NULL,version=version+1,updated=? WHERE state='active'""",(now,))
        cx.execute("UPDATE studio_goal_plans SET review_key=NULL WHERE review_key IS NOT NULL")
    if "studio_worktree_reviews" in tables:
        change("review_grants_revoked","""UPDATE studio_worktree_reviews SET state='interrupted',writer=NULL,updated=?
                   WHERE state IN ('approved','applying')""",(now,))
        cx.execute("UPDATE studio_worktree_reviews SET writer=NULL WHERE writer IS NOT NULL")
    if "studio_worktrees" in tables:
        # Sealed schema was checked byte-for-byte before this migration. Revoke prior checkouts
        # while restoring its immutable state trigger in the same private transaction.
        name="studio_wt_finish_immutable";sql=cx.execute("SELECT sql FROM sqlite_schema WHERE name=?",(name,)).fetchone()[0]
        cx.execute("DROP TRIGGER studio_wt_finish_immutable")
        change("worktrees_detached","UPDATE studio_worktrees SET state='failed',updated=? WHERE state IN ('creating','ready')",(stamp,))
        cx.execute(sql)
    return counts


def restore_backup(bundle,into):
    """Produce a verified inert DB in a NEW separate folder; no external paths are modified."""
    folder,dest=_path(bundle),_path(into)
    if dest.is_relative_to(folder) or folder.is_relative_to(dest):_fail("Restore directory must be separate from the bundle.")
    m=verify_backup(folder)
    _fresh_dir(dest)
    tmp=dest/(".restore-incomplete-"+secrets.token_hex(16))
    try:
        with _new(tmp) as out:
            pair=_hash(folder/DB,out);out.flush();os.fsync(out.fileno())
        if pair!=(m["size_bytes"],m["sha256"]):_fail("Backup changed during restore.")
        with closing(_open(tmp,"rw")) as cx:
            tables,h=_integrity(cx)
            if h!=m["schema_sha256"]:_fail("Unrecognized backup schema.")
            cx.execute("BEGIN IMMEDIATE")
            try:
                counts=_inert(cx,tables)
                if _integrity(cx)[1]!=h:_fail("Restored schema mismatch.")
                cx.commit()
            except BaseException:cx.rollback();raise
        if _seal(tmp)!=h:_fail("Restored schema mismatch.")
        size,sha=_hash(tmp)
        _publish(tmp,dest/DB);_sync_dir(dest)
        return {"format":FORMAT,"database":DB,"restore":"inert","bytes":size,"sha256":sha,
                "backup_sha256":m["sha256"],"reset":counts}
    finally:_discard(tmp)


def main(argv=None):
    cli=argparse.ArgumentParser(description="Local Studio SQLite backup. Never starts the server or overwrites a database.")
    commands=cli.add_subparsers(dest="action",required=True)
    create=commands.add_parser("create");create.add_argument("--source",required=True);create.add_argument("--out",required=True)
    verify=commands.add_parser("verify");verify.add_argument("--backup",required=True)
    restore=commands.add_parser("restore");restore.add_argument("--backup",required=True);restore.add_argument("--into",required=True)
    args=cli.parse_args(argv)
    try:
        result=(create_backup(args.source,args.out) if args.action=="create" else
                verify_backup(args.backup) if args.action=="verify" else restore_backup(args.backup,args.into))
        print(_json(result));return 0
    except BackupError as exc:
        print("Studio backup: "+str(exc),file=sys.stderr);return 2
    except (OSError,ValueError,TypeError,OverflowError,RecursionError,sqlite3.Error):
        print("Studio backup: invalid, unavailable or changing local file; no existing destination was replaced.",file=sys.stderr)
        return 2


if __name__=="__main__":raise SystemExit(main())
