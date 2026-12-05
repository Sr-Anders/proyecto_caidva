import os

from dotenv import load_dotenv

load_dotenv()


def get_admin_ids():
    raw_ids = os.getenv('TELEGRAM_ADMIN_IDS', '')
    if not raw_ids.strip():
        return ()

    try:
        admin_ids = tuple({int(value.strip()) for value in raw_ids.split(',') if value.strip()})
    except ValueError as error:
        raise ValueError('TELEGRAM_ADMIN_IDS must contain comma-separated numeric Telegram IDs.') from error

    if any(admin_id <= 0 for admin_id in admin_ids):
        raise ValueError('TELEGRAM_ADMIN_IDS must contain private-chat user IDs, not group IDs.')

    return admin_ids


def get_bot_token():
    return os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
