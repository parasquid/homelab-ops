#!/usr/bin/python3
"""Single-user Suwayomi queue recovery. Never infer intent from STOPPED."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.request

LOCK = '/run/lock/suwayomi-update.lock'
CONFIG = Path('/etc/default/suwayomi-queue-watchdog')
URL = 'http://127.0.0.1:4567/api/graphql'


def active(q):
    return [x for x in q['queue'] if x['state'] in ('QUEUED', 'DOWNLOADING')
            and not x['chapter']['isDownloaded']]


def signature(q):
    return [[x['chapter']['id'], x['state'], x['progress'], x['tries']]
            for x in q['queue']]


def check(state, queue, now, arm=False):
    sig = signature(queue)
    stopped = queue['state'] == 'STOPPED'
    if not active(queue) or queue['state'] not in ('STARTED', 'STOPPED'):
        return {}, 'wait'
    if state.get('signature') != sig or state.get('status') != queue['state']:
        state = dict(signature=sig, status=queue['state'], since=now)
    if arm and stopped:
        state = dict(state, armed=True, since=now)
    if stopped and not state.get('armed'):
        return {}, 'wait'
    if now - state['since'] >= 900 and not state.get('attempted'):
        return state, 'recover'
    return state, 'wait'


def save(path, obj):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w') as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def api(query, timeout=10):
    request = urllib.request.Request(URL, json.dumps({'query': query}).encode(),
                                     {'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        result = json.load(response)
    if result.get('errors') or not result.get('data'):
        raise RuntimeError('GraphQL operation failed')
    return result['data']


def status():
    return api('{downloadStatus{state queue{position state progress tries chapter{id isDownloaded}}}}')['downloadStatus']


def restore(path, ids):
    q = status()
    present = {x['chapter']['id'] for x in q['queue']}
    missing = [i for i in ids if i not in present]
    pending = []
    for n in range(0, len(missing), 40):
        batch = missing[n:n+40]
        result = api('{' + ' '.join('c%d:chapter(id:%d){id isDownloaded}' % (i, i)
                                    for i in batch) + '}')
        pending.extend(i for i in batch if result['c%d' % i]['isDownloaded'] is False)
    if pending:
        current = status()
        if current != q or (current['state'] == 'STOPPED' and active(current)):
            raise RuntimeError('possible pause during restore')
        api('mutation{enqueueChapterDownloads(input:{ids:%s}){__typename}}' % json.dumps(pending), 40)
        queued = {x['chapter']['id'] for x in status()['queue']}
        for i in pending:
            if i not in queued and not api('{chapter(id:%d){isDownloaded}}' % i)['chapter']['isDownloaded']:
                raise RuntimeError('incomplete restoration')
    print('restore submitted=%d' % len(pending))
    path.rename(path.with_name('last-recovery.json'))


def run(root, arm=False):
    statefile = root / 'state.json'
    pending = root / 'pending.json'
    if pending.exists():
        restore(pending, json.loads(pending.read_text()))
        return
    q = status()
    state = json.loads(statefile.read_text()) if statefile.exists() else {}
    now = int(time.time())
    if arm and (q['state'] != 'STOPPED' or not active(q)):
        raise ValueError('no stopped runnable queue')
    new, action = check(state, q, now, arm)
    save(statefile, new)
    print('status=%s runnable=%d total=%d action=%s armed=%s' %
          (q['state'], len(active(q)), len(q['queue']), action, bool(new.get('armed'))))
    if action != 'recover':
        return
    cooldown = root / 'restart.json'
    if cooldown.exists() and now - json.loads(cooldown.read_text()) < 3600:
        print('restart cooldown')
        return
    if status() != q:
        return
    ids = [int(x['chapter']['id']) for x in active(q)]
    save(root / 'snapshot.json', ids)
    try:
        api('mutation{startDownloader(input:{}){__typename}}', 40)
    except (OSError, RuntimeError):
        print('Resume failed, checking progress')
    time.sleep(30)
    if status() != q:
        print('queue changed, cancelling restart')
        return
    save(statefile, dict(new, attempted=True, armed=False))
    save(cooldown, now)
    save(pending, ids)
    print('restarting Suwayomi')
    subprocess.run(['/usr/bin/docker', 'restart', '-t', '60', 'suwayomi'],
                   timeout=100, check=True)
    for _ in range(30):
        time.sleep(5)
        try:
            status()
            break
        except (RuntimeError, OSError):
            continue
    else:
        raise RuntimeError('API unavailable')
    time.sleep(10)
    restore(pending, ids)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--arm-stopped', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    cfg = dict(line.split('=', 1) for line in CONFIG.read_text().splitlines() if line)
    mount = Path(cfg['MOUNT'])
    with open(LOCK, 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('maintenance lock busy')
            return 1 if args.arm_stopped else 0
        uuid = subprocess.check_output(['findmnt', '-rn', '-M', str(mount), '-o', 'UUID'],
                                       text=True).strip()
        if not uuid or uuid != cfg['UUID']:
            raise ValueError('wrong mount')
        root = mount / 'watchdog'
        root.mkdir(mode=0o700, exist_ok=True)
        run(root, args.arm_stopped)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        print('watchdog failed:', type(exc).__name__)
        raise SystemExit(1)
