from logger import logger

import asyncio

import requests


class Telegram:
    def __init__(self, token: str, chat_id: str):
        self._token = token
        self._chat_id = chat_id

        self.url = None
        self._set_url()

    def _set_url(self):
        self.url = f"https://api.telegram.org/bot{self._token}/sendMessage"

    async def send_message(self, message, *, retries: int = 3,
                           retry_delay: float = 3.0) -> bool:
        """Send a Telegram message. Retries transient network failures (Telegram's API
        read-times-out fairly often). Never raises — returns True/False — so callers
        (ideally fire-and-forget) are unaffected. Each attempt has a 10s timeout so a
        hung request can't wedge the worker thread indefinitely."""
        payload = {'chat_id': self._chat_id, 'text': message}
        for attempt in range(1, retries + 1):
            try:
                response = await asyncio.to_thread(
                    requests.post, self.url, data=payload, timeout=10)
                if response.status_code == 200:
                    return True
                logger.error(f"Telegram returned {response.status_code}: {response.text}")
            except requests.exceptions.RequestException as err:
                logger.warning(f"[telegram] send attempt {attempt}/{retries} failed: {err}")
            if attempt < retries:
                await asyncio.sleep(retry_delay)
        logger.error("[telegram] message not delivered after retries")
        return False
