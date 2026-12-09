import os
import glob
import requests
from datetime import datetime

TOKEN = os.environ['TELEGRAM_BOT_TOKEN']
CHAT_ID = os.environ['TELEGRAM_CHAT_ID']
BACKUP_DIR = os.environ.get('BACKUP_DIR', '/tmp/backups')

def send_file(filepath):
    """Upload one encrypted backup. Returns True only on success."""
    filename = os.path.basename(filepath)
    size = os.path.getsize(filepath) / (1024 * 1024)
    print(f"Uploading {filename} ({size:.1f} MB)...")
    with open(filepath, 'rb') as f:
        res = requests.post(
            f'https://api.telegram.org/bot{TOKEN}/sendDocument',
            data={
                'chat_id': CHAT_ID,
                'caption': f'\U0001F5C4 Backup (age-encrypted): {filename}\n\U0001F4C5 {datetime.now().strftime("%Y-%m-%d %H:%M")}\n\U0001F4E6 {size:.1f} MB'
            },
            files={'document': (filename, f)},
            timeout=300,
        )
    if res.ok:
        print(f"\u2705 {filename} uploaded successfully")
        return True
    print(f"\u274C Failed to upload {filename}: {res.text}")
    return False

def send_message(text):
    requests.post(
        f'https://api.telegram.org/bot{TOKEN}/sendMessage',
        data={'chat_id': CHAT_ID, 'text': text, 'parse_mode': 'HTML'},
        timeout=30,
    )

if __name__ == '__main__':
    # Only ever upload age-encrypted backups, never plaintext dumps.
    files = sorted(glob.glob(f'{BACKUP_DIR}/*.age'))

    if not files:
        send_message('\u274C No encrypted backup files found!')
        exit(1)

    send_message(f'\U0001F680 <b>Gnode Backup Started</b>\n\U0001F4C5 {datetime.now().strftime("%Y-%m-%d %H:%M")}\n\U0001F4E6 {len(files)} encrypted files to upload')

    failed = 0
    for f in files:
        if send_file(f):
            os.remove(f)
        else:
            # Keep the file so the next run retries it.
            failed += 1

    if failed:
        send_message(f'\u26A0\uFE0F <b>{failed} backup(s) failed to upload</b> and were kept for retry.')
        exit(1)
    send_message('\u2705 <b>All backups uploaded successfully!</b>')
