"""Bounded asynchronous sample journal with exact conflict checks and CSV export."""
import csv
import hashlib
import json
from pathlib import Path
import queue
import sqlite3
import threading
import time
from . import __version__


def write_json(path, value):
    path=Path(path);tmp=path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8');tmp.replace(path)


class Archive:
    def __init__(self, directory, meta):
        self.path=Path(directory).resolve();self.path.mkdir(parents=True,exist_ok=False)
        self.meta=dict(meta,app_version=__version__);write_json(self.path/'metadata.json',self.meta)
        self.queue=queue.Queue(maxsize=256)
        self.ready=threading.Event();self.error=None;self.count=0;self.latest=-1;self.contiguous=-1
        self.transactions=0;self.last_commit_ms=0.;self.max_commit_ms=0.
        self.thread=threading.Thread(target=self._writer,name='raw-journal',daemon=True)
        self.thread.start()
        if not self.ready.wait(5):raise RuntimeError('Raw journal startup timeout')
        self.check()

    def check(self):
        if self.error:raise RuntimeError('Raw journal: '+str(self.error)) from self.error

    def append(self, rows, block=False):
        self.check()
        if not rows:return
        try:self.queue.put(('samples',list(rows)),block=block,timeout=2 if block else None)
        except queue.Full as exc:raise RuntimeError('Raw journal queue full; recording cannot remain lossless') from exc

    def event(self, value):
        self.check()
        try:self.queue.put_nowait(('event',dict(value)))
        except queue.Full as exc:raise RuntimeError('Event journal queue full') from exc

    def reader(self):
        return sqlite3.connect((self.path/'raw.sqlite').as_uri()+'?mode=ro',uri=True,timeout=2)

    def fetch(self, after, limit=128, upto=None, connection=None):
        own=connection is None;c=connection or self.reader()
        try:
            if upto is None:
                return c.execute('SELECT seq,t_us,raw_adc,input_v,label FROM samples WHERE seq>? ORDER BY seq LIMIT ?', (after,limit)).fetchall()
            return c.execute('SELECT seq,t_us,raw_adc,input_v,label FROM samples WHERE seq>? AND seq<=? ORDER BY seq LIMIT ?', (after,upto,limit)).fetchall()
        finally:
            if own:c.close()

    def get(self, seq, connection=None):
        rows=self.fetch(seq-1,1,connection=connection)
        return rows[0] if rows and rows[0][0]==seq else None

    def nearest(self, t_us):
        c=self.reader()
        try:
            before=c.execute('SELECT seq,t_us,raw_adc,input_v,label FROM samples WHERE t_us<=? ORDER BY t_us DESC LIMIT 1',(t_us,)).fetchone()
            after=c.execute('SELECT seq,t_us,raw_adc,input_v,label FROM samples WHERE t_us>=? ORDER BY t_us LIMIT 1',(t_us,)).fetchone()
            candidates=[r for r in [before,after] if r]
            return min(candidates,key=lambda r:abs(r[1]-t_us)) if candidates else None
        finally:c.close()

    def _commit_rows(self,c,rows):
        # One transaction per group, not per incoming network packet. Exact
        # duplicate checks remain mandatory, including timestamp collisions.
        rows=[tuple(row) if len(row)==5 else tuple(row)+('',) for row in rows]
        started=time.monotonic();before=c.total_changes
        try:
            c.executemany('INSERT OR IGNORE INTO samples VALUES(?,?,?,?,?)',rows)
            changed=c.total_changes-before
            if changed!=len(rows):
                stored={};seqs=list(dict.fromkeys(row[0] for row in rows))
                for start in range(0,len(seqs),500):
                    keys=seqs[start:start+500]
                    query='SELECT seq,t_us,raw_adc,input_v,label FROM samples WHERE seq IN ('+','.join('?' for _ in keys)+')'
                    for row in c.execute(query,keys):stored[row[0]]=row
                for row in rows:
                    if stored.get(row[0])!=row:raise ValueError('Conflicting duplicate/timestamp at seq '+str(row[0]))
            c.commit()
        except BaseException:
            try:c.rollback()
            except sqlite3.Error:pass
            raise
        self.transactions+=1;self.last_commit_ms=(time.monotonic()-started)*1000
        self.max_commit_ms=max(self.max_commit_ms,self.last_commit_ms)
        self.count+=changed;self.latest=max(self.latest,max(row[0] for row in rows))
        if min(row[0] for row in rows)<=self.contiguous+1:
            while True:
                next_rows=c.execute('SELECT seq FROM samples WHERE seq>? ORDER BY seq LIMIT 4096',(self.contiguous,)).fetchall()
                old=self.contiguous
                for (seq,) in next_rows:
                    if seq!=self.contiguous+1:break
                    self.contiguous=seq
                if self.contiguous==old or len(next_rows)<4096:break

    def _writer(self):
        c=None
        try:
            c=sqlite3.connect(self.path/'raw.sqlite',timeout=3)
            c.execute('PRAGMA journal_mode=WAL');c.execute('PRAGMA synchronous=NORMAL')
            c.execute('CREATE TABLE samples(seq INTEGER PRIMARY KEY,t_us INTEGER UNIQUE NOT NULL,raw_adc INTEGER,input_v REAL NOT NULL,label TEXT NOT NULL)')
            c.commit();self.ready.set()
            pending=False;item=None
            with (self.path/'events.jsonl').open('w',encoding='utf-8') as events:
                while True:
                    if not pending:item=self.queue.get()
                    pending=False
                    if item is None:break
                    kind,rows=item
                    if kind=='barrier':rows.set();continue
                    if kind=='event':
                        events.write(json.dumps(rows,ensure_ascii=False,allow_nan=False)+'\n');events.flush();continue
                    group=list(rows)
                    while len(group)<4096:
                        try:next_item=self.queue.get_nowait()
                        except queue.Empty:break
                        if next_item is None or next_item[0]!='samples':
                            item=next_item;pending=True;break
                        group.extend(next_item[1])
                    self._commit_rows(c,group)
        except BaseException as exc:
            self.error=exc;self.ready.set()
        finally:
            if c:c.close()

    def flush(self, timeout=5):
        deadline=time.monotonic()+timeout
        # A barrier completes only after every preceding transaction commits.
        done=threading.Event()
        self.queue.put(('barrier',done),timeout=timeout)
        while not done.wait(.02):
            self.check()
            if time.monotonic()>deadline:raise TimeoutError('Journal flush timeout')
        self.check()

    def close(self, status='completed', error=None):
        if self.thread.is_alive():
            try:self.queue.put(None,timeout=5)
            except queue.Full:raise RuntimeError('Raw journal cannot drain')
            self.thread.join(10)
            if self.thread.is_alive():raise RuntimeError('Raw journal shutdown timeout')
        summary=dict(status='failed' if self.error or error else status,error=str(self.error or error) if self.error or error else None,
                     raw_samples=self.count,last_seq=self.latest,contiguous_seq=self.contiguous,
                     missing_sequences=max(0,self.latest+1-self.count),write_transactions=self.transactions,max_commit_ms=self.max_commit_ms)
        try:
            c=self.reader()
            with (self.path/'raw.csv').open('w',newline='',encoding='utf-8') as f:
                w=csv.writer(f);w.writerow(['seq','t_us','raw_adc','input_v','label'])
                for row in c.execute('SELECT seq,t_us,raw_adc,input_v,label FROM samples ORDER BY seq'):w.writerow(row)
            c.close()
            digest=hashlib.sha256()
            with (self.path/'raw.csv').open('rb') as source:
                for chunk in iter(lambda:source.read(1024*1024),b''):digest.update(chunk)
            summary['raw_csv_sha256']=digest.hexdigest()
        except Exception as exc:
            summary['status']='failed';summary['export_error']=str(exc)
        write_json(self.path/'summary.json',summary)
        return summary
