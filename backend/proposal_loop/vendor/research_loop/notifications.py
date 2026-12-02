"""Persistent human inbox plus retriable Windows notifications, independent of UI."""
import hashlib
import json
import os
import subprocess
import time

from .redaction import redact_secrets


class Notifications:
    def __init__(self, store, sender=None):
        self.store = store
        self.sender = sender or windows_toast
        with store.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS notifications(id TEXT PRIMARY KEY,run_id TEXT,kind TEXT,body TEXT,created REAL,state TEXT,attempts INTEGER,next_at REAL,ack_at REAL,delivered_at REAL,last_error TEXT)")

    def enqueue(self, run, kind, message):
        safe = redact_secrets(message)[:2500]
        identifier = hashlib.sha256((run["id"] + kind + safe).encode()).hexdigest()[:24]
        body = {"title": run["title"], "message": safe, "run_id": run["id"], "kind": kind,
                "url": "http://127.0.0.1:30143/research?run=" + run["id"]}
        with self.store.connect() as db:
            db.execute("INSERT OR IGNORE INTO notifications VALUES(?,?,?,?,?,'pending',0,?,NULL,NULL,NULL)",
                       (identifier, run["id"], kind, json.dumps(body,ensure_ascii=False), time.time(), time.time()))
        return identifier

    def list(self):
        with self.store.connect() as db:
            rows = db.execute("SELECT id,run_id,kind,body,created,state,attempts,ack_at,delivered_at,last_error FROM notifications ORDER BY created DESC LIMIT 100").fetchall()
        return [{"id":r[0],"run_id":r[1],"kind":r[2],"body":json.loads(r[3]),"created":r[4],"delivery_state":r[5],
                 "attempts":r[6],"ack_at":r[7],"delivered_at":r[8],"last_error":r[9]} for r in rows]

    def acknowledge(self, identifier):
        with self.store.connect() as db:
            cursor=db.execute("UPDATE notifications SET ack_at=? WHERE id=?",(time.time(),identifier))
            if not cursor.rowcount: raise KeyError(identifier)

    def drain(self):
        with self.store.connect() as db:
            rows=db.execute("SELECT id,body,attempts FROM notifications WHERE ack_at IS NULL AND state IN ('pending','retrying') AND next_at<=? ORDER BY created LIMIT 3",(time.time(),)).fetchall()
        for identifier,body,attempts in rows:
            try:
                self.sender(json.loads(body))
                with self.store.connect() as db:
                    db.execute("UPDATE notifications SET state='queued_to_os',attempts=attempts+1,delivered_at=?,last_error=NULL WHERE id=?",(time.time(),identifier))
                self.store.event(json.loads(body)["run_id"],"notification_dispatched","Windows accepted a notification request. This does not prove the user saw it; the inbox remains unread until explicit acknowledgement.")
            except Exception as error:
                with self.store.connect() as db:
                    db.execute("UPDATE notifications SET state='retrying',attempts=attempts+1,next_at=?,last_error=? WHERE id=?",
                               (time.time()+min(300,5*2**min(attempts,6)),redact_secrets(str(error))[:1000],identifier))


def windows_toast(body):
    if os.name != "nt": raise RuntimeError("OS notification transport is unavailable on this platform; persistent inbox remains active")
    # Body arrives on stdin. It is never interpolated into executable PowerShell.
    script = r'''
$ErrorActionPreference='Stop'
[Console]::InputEncoding=[System.Text.UTF8Encoding]::new()
[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new()
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastGeneric"><text>Research Loop</text><text></text><text></text></binding></visual></toast>')
$nodes=$xml.GetElementsByTagName('text')
$nodes.Item(1).InnerText=[string]$payload.title
$nodes.Item(2).InnerText=[string]$payload.message
$toast=[Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Microsoft.Windows.PowerShell').Show($toast)
Write-Output 'queued_to_os'
'''
    result=subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",script],
        input=json.dumps(body,ensure_ascii=False),text=True,encoding="utf-8",capture_output=True,timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode or "queued_to_os" not in result.stdout:
        raise RuntimeError("Windows notification dispatch failed: " + (result.stderr or result.stdout)[-1200:])
